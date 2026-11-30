"""Regression tests for blank-word and empty-state bugs on the public gallery."""

import re

import pytest
from fastapi.testclient import TestClient

from ai_artist.personality.moods import DEFAULT_MOOD, Mood, normalize_mood
from ai_artist.web.app import app


@pytest.fixture
def home_html() -> str:
    resp = TestClient(app).get("/")
    assert resp.status_code == 200
    return resp.text


def test_presence_line_never_renders_blank_mood_word(home_html):
    """'Lumira is feeling .' must never ship with an empty mood word."""
    match = re.search(
        r'<em id="room-presence-mood">(.*?)</em>', home_html, flags=re.DOTALL
    )
    assert match, "presence mood element missing"
    word = match.group(1).strip()
    assert word, "mood word is blank: renders 'Lumira is feeling .'"
    assert word in {m.value for m in Mood}


def test_presence_line_not_hidden_by_default(home_html):
    assert not re.search(r'<p[^>]*id="room-presence"[^>]*\bhidden\b', home_html)


def test_gallery_has_noscript_explanation(home_html):
    assert "<noscript>" in home_html
    assert "JavaScript" in home_html


@pytest.mark.parametrize("raw", [None, "", "   ", "not-a-mood"])
def test_normalize_mood_falls_back_to_default(raw):
    assert normalize_mood(raw) == DEFAULT_MOOD.value


def test_normalize_mood_keeps_valid_mood():
    assert normalize_mood(" Serene ") == "serene"
    assert normalize_mood(Mood.BOLD) == "bold"
