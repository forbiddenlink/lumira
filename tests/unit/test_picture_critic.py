"""The critic looks at the picture, and says nothing when it cannot."""

import base64
import io
from types import SimpleNamespace

import pytest
from PIL import Image

from ai_artist.intelligence.picture_critic import PictureCritique, critique_picture


class _Messages:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.result, Exception):
            raise self.result
        return SimpleNamespace(
            parsed_output=self.result, stop_reason="end_turn", usage=None
        )


def _client(result):
    return SimpleNamespace(messages=_Messages(result))


@pytest.fixture(autouse=True)
def _no_budget(monkeypatch):
    monkeypatch.setattr(
        "ai_artist.core.spend_guard._reserve_budget", lambda *a, **k: ("day", None)
    )


def _look(client):
    return critique_picture(
        client,
        model="m",
        image=Image.new("RGBA", (2000, 1000), "red"),
        prompt="a red room",
        subject="a red room",
        recent_titles=["Old Red"],
    )


def test_sends_a_small_jpeg_before_the_question():
    client = _client(PictureCritique(score=0.8, title="Red", wall_note="n", flaw="f"))
    assert _look(client).title == "Red"
    image_block, text_block = client.messages.calls[0]["messages"][0]["content"]
    sent = Image.open(io.BytesIO(base64.b64decode(image_block["source"]["data"])))
    assert sent.format == "JPEG"
    assert max(sent.size) <= 768
    assert "a red room" in text_block["text"]
    assert "Old Red" in text_block["text"]


@pytest.mark.parametrize(("raw", "kept"), [(1.7, 1.0), (-0.2, 0.0), (0.61234, 0.6123)])
def test_score_stays_between_zero_and_one(raw, kept):
    client = _client(PictureCritique(score=raw, title="T", wall_note="", flaw=""))
    assert _look(client).score == kept


@pytest.mark.parametrize("result", [None, RuntimeError("down"), ValueError("bad json")])
def test_no_verdict_is_none_not_a_made_up_score(result):
    assert _look(_client(result)) is None
