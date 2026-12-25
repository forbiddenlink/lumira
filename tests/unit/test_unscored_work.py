"""A piece nobody scored is unknown, not a zero."""

from ai_artist.personality.enhanced_memory import EnhancedMemorySystem, episode_score


def test_missing_score_is_none_not_zero():
    assert episode_score({"details": {}}) is None
    assert episode_score({"details": {"score": None}, "outcome": None}) is None
    assert episode_score({"details": {}, "outcome": {"score": 0.7}}) == 0.7


def test_unscored_pieces_do_not_lower_a_moods_average(tmp_path):
    memory = EnhancedMemorySystem(memory_file=tmp_path / "memory.json")
    for details in ({"score": 0.8}, {}, {"score": None}):
        memory.episodic.episodes.append(
            {
                "event_type": "creation",
                "details": details,
                "emotional_state": {"mood": "bold"},
                "timestamp": "2026-12-25T10:00:00",
            }
        )

    best = memory.generate_insights()["best_performing_mood"]
    trend = memory.get_evolution_timeline()["score_trend"]

    assert best["avg_score"] == 0.8
    assert trend[0]["avg_score"] == 0.8
    assert trend[0]["count"] == 3
