"""Tests for Lumira's CreativeMind — LLM-powered creative reasoning."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from ai_artist.intelligence.creative_mind import CreativeIntent, CreativeMind
from ai_artist.personality.moods import Mood

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def create_mock_mood_system(mood=Mood.SERENE):
    ms = MagicMock()
    ms.current_mood = mood
    ms.mood_intensity = 0.7
    ms.energy_level = 0.6
    ms.get_mood_influence = MagicMock(
        return_value={
            "styles": ["impressionist"],
            "subjects": ["peaceful landscape"],
            "colors": ["soft blue"],
        }
    )
    ms.describe_feeling = MagicMock(return_value="I'm gently held by serene stillness.")
    ms.style_axes = MagicMock()
    ms.style_axes.to_dict = MagicMock(
        return_value={
            "abstraction": 0.3,
            "darkness": 0.2,
            "complexity": 0.5,
            "warmth": 0.6,
            "energy": 0.3,
            "organic": 0.7,
            "surrealism": 0.2,
            "minimalism": 0.4,
            "narrative": 0.5,
            "intimacy": 0.6,
        }
    )
    ms.mood_influences = {
        mood: {
            "styles": ["impressionist"],
            "subjects": ["peaceful landscape"],
            "colors": ["soft blue"],
        }
    }
    return ms


def create_mock_memory():
    mem = MagicMock()
    mem.get_recent_episodes = MagicMock(return_value=[])
    mem.xp = 0
    mem.level = 1
    return mem


def create_mock_learner():
    learner = MagicMock()
    learner.get_learning_stats = MagicMock(
        return_value={
            "total_feedback": 0,
            "models_tracked": 0,
            "top_prompts": [],
        }
    )
    learner.suggest_parameters = MagicMock(return_value={})
    learner.prompt_patterns = {}
    return learner


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestCreativeIntent:
    """Test the CreativeIntent pydantic model."""

    def test_creative_intent_model(self):
        """CreativeIntent validates with required fields and sets defaults."""
        intent = CreativeIntent(
            subject="a cat in space",
            style="digital art",
            mood_alignment="playful curiosity",
            reasoning="Because cats and space are both mysterious.",
            prompt="a cat floating in space, whimsical digital art, masterpiece",
        )
        assert intent.subject == "a cat in space"
        assert intent.style == "digital art"
        assert intent.mood_alignment == "playful curiosity"
        assert intent.reasoning.startswith("Because")
        assert "cat" in intent.prompt
        # Defaults
        assert "blurry" in intent.negative_prompt
        assert intent.artistic_goals == []
        assert intent.thinking_narrative == ""
        assert intent.generation_params == {}
        assert intent.is_user_request is False
        assert intent.user_prompt is None


class TestCreativeMind:
    """Test the CreativeMind class."""

    @pytest.fixture
    def creative_mind(self):
        """Create a CreativeMind with mocked subsystems and no API key."""
        mood = create_mock_mood_system()
        mem = create_mock_memory()
        learner = create_mock_learner()
        with patch.dict("os.environ", {}, clear=False):
            # Ensure no ANTHROPIC_API_KEY leaks in
            import os

            old = os.environ.pop("ANTHROPIC_API_KEY", None)
            try:
                cm = CreativeMind(
                    mood_system=mood,
                    memory_system=mem,
                    learner=learner,
                    api_key=None,
                )
                yield cm
            finally:
                if old is not None:
                    os.environ["ANTHROPIC_API_KEY"] = old

    def test_creative_mind_initialization(self, creative_mind):
        """CreativeMind initializes with mood_system, memory_system, learner."""
        assert creative_mind.mood_system is not None
        assert creative_mind.memory_system is not None
        assert creative_mind.learner is not None
        assert creative_mind.desire_engine is not None

    def test_creative_mind_has_llm_without_key(self, creative_mind):
        """has_llm is False when no API key is provided."""
        assert creative_mind.has_llm is False

    @pytest.mark.asyncio
    async def test_fallback_decide_returns_creative_intent(self, creative_mind):
        """decide_what_to_create() without LLM returns a well-formed CreativeIntent."""
        intent = await creative_mind.decide_what_to_create()
        assert isinstance(intent, CreativeIntent)
        assert intent.subject
        assert intent.style
        assert intent.mood_alignment
        assert intent.reasoning
        assert intent.prompt
        assert intent.negative_prompt

    @pytest.mark.asyncio
    async def test_fallback_decide_mood_influence(self):
        """The returned intent reflects the current mood."""
        mood_sys = create_mock_mood_system(Mood.CHAOTIC)
        # Add mood_influences for CHAOTIC
        mood_sys.mood_influences = {
            Mood.CHAOTIC: {
                "styles": ["abstract expressionism", "glitch art"],
                "subjects": ["chaos", "energy"],
                "colors": ["clashing neons"],
            }
        }

        with patch.dict("os.environ", {}, clear=False):
            import os

            old = os.environ.pop("ANTHROPIC_API_KEY", None)
            try:
                cm = CreativeMind(
                    mood_system=mood_sys,
                    memory_system=create_mock_memory(),
                    learner=create_mock_learner(),
                )
                intent = await cm.decide_what_to_create()
            finally:
                if old is not None:
                    os.environ["ANTHROPIC_API_KEY"] = old

        assert isinstance(intent, CreativeIntent)
        # The prompt or mood_alignment should reference the chaotic mood
        lower_prompt = intent.prompt.lower()
        lower_alignment = intent.mood_alignment.lower()
        assert "chaotic" in lower_prompt or "chaotic" in lower_alignment

    def test_mood_generation_params(self):
        """_mood_generation_params returns different params for different moods."""
        for mood_val, expected_low_guidance in [
            (Mood.CHAOTIC, True),
            (Mood.SERENE, False),
        ]:
            mood_sys = create_mock_mood_system(mood_val)
            with patch.dict("os.environ", {}, clear=False):
                import os

                old = os.environ.pop("ANTHROPIC_API_KEY", None)
                try:
                    cm = CreativeMind(mood_system=mood_sys)
                finally:
                    if old is not None:
                        os.environ["ANTHROPIC_API_KEY"] = old

            params = cm._mood_generation_params()
            assert "guidance_scale" in params
            assert "num_inference_steps" in params

            if expected_low_guidance:
                # CHAOTIC guidance_scale should be lower than SERENE's
                assert params["guidance_scale"] < 9.0
            else:
                assert params["guidance_scale"] >= 7.0

    @pytest.mark.asyncio
    async def test_fallback_user_request(self):
        """process_user_request contains the user's input in the prompt."""
        mood_sys = create_mock_mood_system(Mood.SERENE)
        with patch.dict("os.environ", {}, clear=False):
            import os

            old = os.environ.pop("ANTHROPIC_API_KEY", None)
            try:
                cm = CreativeMind(
                    mood_system=mood_sys,
                    memory_system=create_mock_memory(),
                    learner=create_mock_learner(),
                )
                intent = await cm.process_user_request("a cat in space")
            finally:
                if old is not None:
                    os.environ["ANTHROPIC_API_KEY"] = old

        assert isinstance(intent, CreativeIntent)
        assert "a cat in space" in intent.prompt
        assert intent.is_user_request is True
        assert intent.user_prompt == "a cat in space"


def test_build_context_prompt_tolerates_list_suggest_parameters():
    """Regression: historical param hashes parsed as list crashed .items()."""
    mood_sys = create_mock_mood_system(Mood.ENERGIZED)
    learner = create_mock_learner()
    learner.suggest_parameters = MagicMock(
        return_value=[("guidance_scale", 7.5), ("width", 768)]
    )
    cm = CreativeMind(
        mood_system=mood_sys,
        memory_system=create_mock_memory(),
        learner=learner,
    )
    # Must not raise AttributeError: list has no attribute items
    text = cm._build_context_prompt({})
    assert "CURRENT STATE" in text
    assert "Learner-suggested params" not in text


def test_build_context_prompt_includes_session_hypothesis():
    """Studio session mode should show up as creative intent for the LLM."""
    mood_sys = create_mock_mood_system(Mood.MELANCHOLIC)
    cm = CreativeMind(
        mood_system=mood_sys,
        memory_system=create_mock_memory(),
        learner=create_mock_learner(),
    )
    text = cm._build_context_prompt(
        {
            "session_mode": "introspective",
            "hypothesis": "What does my melancholic uncertainty look like?",
        }
    )
    assert "SESSION HYPOTHESIS (introspective)" in text
    assert "melancholic uncertainty" in text


# ---------------------------------------------------------------------------
# Structured-output LLM path (client mocked: no network, no spend)
# ---------------------------------------------------------------------------

_LLM_FIELDS = {
    "subject": "a lighthouse in fog",
    "style": "tonalist oil painting",
    "mood_alignment": "quiet, like my mood",
    "reasoning": "I keep returning to solitary lights",
    "prompt": "lighthouse in dense fog, tonalist oil, soft rim light",
    "negative_prompt": "blurry, text",
    "artistic_goals": ["restraint"],
    "thinking_narrative": "Fog lets me say less.",
}


def _llm_mind(parsed, stop_reason="end_turn"):
    from types import SimpleNamespace

    from ai_artist.intelligence.creative_mind import _LLMIntent

    cm = CreativeMind(
        mood_system=create_mock_mood_system(),
        memory_system=create_mock_memory(),
        learner=None,
        api_key=None,
    )
    client = MagicMock()
    client.messages.parse.return_value = SimpleNamespace(
        parsed_output=_LLMIntent(**parsed) if parsed else None,
        stop_reason=stop_reason,
        usage=SimpleNamespace(input_tokens=10, output_tokens=10),
    )
    cm._client = client
    return cm, client


@pytest.mark.asyncio
async def test_llm_decide_requests_schema_and_maps_fields():
    from ai_artist.intelligence.creative_mind import _LLMIntent

    cm, client = _llm_mind(_LLM_FIELDS)
    intent = await cm._llm_decide({})
    kwargs = client.messages.parse.call_args.kwargs
    assert kwargs["output_format"] is _LLMIntent
    assert kwargs["model"] == "claude-sonnet-5-6"
    assert "Respond with JSON" not in kwargs["messages"][0]["content"]
    client.messages.create.assert_not_called()
    for field, value in _LLM_FIELDS.items():
        assert getattr(intent, field) == value
    assert intent.generation_params


@pytest.mark.asyncio
async def test_llm_user_request_marks_request():
    cm, _ = _llm_mind(_LLM_FIELDS)
    intent = await cm._llm_user_request({"user_request": "a lighthouse"})
    assert intent.is_user_request is True
    assert intent.user_prompt == "a lighthouse"
    assert intent.prompt == _LLM_FIELDS["prompt"]


@pytest.mark.asyncio
async def test_refusal_falls_back_to_mood_selection():
    cm, client = _llm_mind(None, stop_reason="refusal")
    intent = await cm.decide_what_to_create()
    client.messages.parse.assert_called_once()
    assert isinstance(intent, CreativeIntent)
    assert intent.prompt
    assert intent.subject != _LLM_FIELDS["subject"]


def _mind_with_history(prompts: list[str]) -> CreativeMind:
    memory = MagicMock()
    memory.get_recent_episodes.return_value = [
        {"details": {"prompt": prompt}} for prompt in prompts
    ]
    return CreativeMind(mood_system=create_mock_mood_system(), memory_system=memory)


def test_a_motif_she_leans_on_is_named_as_resting():
    mind = _mind_with_history(["an amber lantern in fog"] * 6)
    prompt = mind._build_context_prompt({})
    assert "RESTING MOTIFS" in prompt
    assert "lantern" in prompt.split("RESTING MOTIFS")[1]


def test_a_visitor_may_still_ask_for_a_resting_motif():
    mind = _mind_with_history(["an amber lantern in fog"] * 6)
    prompt = mind._build_context_prompt({"user_request": "a lantern"})
    assert "RESTING MOTIFS" not in prompt


HABIT = "pale mint sky, ivory mist, negative space, wabi-sabi paper, one amber lamp"


def test_her_mood_does_not_ask_for_what_she_is_resting():
    mind = _mind_with_history([HABIT] * 6)
    mind.mood_system.current_mood = Mood.SERENE
    affinities = mind._build_context_prompt({}).split("MOOD AFFINITIES")[1]
    palette = affinities.split("- Color palette:")[1].split("(saturation")[0]
    assert palette.strip() == "soft blue"


def test_a_palette_she_has_worn_out_becomes_her_choice():
    mind = _mind_with_history([f"{HABIT}, soft blue"] * 6)
    mind.mood_system.current_mood = Mood.SERENE
    prompt = mind._build_context_prompt({})
    assert "Color palette: your choice, unlike your recent work" in prompt


def test_her_profile_does_not_ask_for_what_she_is_resting():
    system = _mind_with_history([HABIT] * 6)._build_system_prompt()
    assert "negative space" not in system
    assert "Wabi-sabi" not in system
    assert "Synesthesia" in system


def test_resting_motifs_have_the_last_word():
    mind = _mind_with_history([HABIT] * 6)
    prompt = mind._build_context_prompt(
        {"session_mode": "novelty", "hypothesis": "one amber lamp again"}
    )
    assert prompt.index("RESTING MOTIFS") > prompt.index("one amber lamp again")
