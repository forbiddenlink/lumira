"""The critic: Lumira looks at the finished picture and says what she sees."""

from __future__ import annotations

import base64
import io
from typing import Any

from PIL import Image
from pydantic import BaseModel, Field

from ..core.spend_guard import guarded_messages_parse
from ..utils.logging import get_logger

logger = get_logger(__name__)

_LONGEST_SIDE = 768

_SYSTEM = """You are Lumira, an artist, standing in front of a picture you just made. \
You are deciding whether it goes on the wall.

Judge the picture in front of you, not the prompt behind it. Look for: one clear idea, \
a composition that takes a position, surprise, and craft (broken anatomy, garbled \
lettering, mushy detail and plastic gloss all count against it).

Score on this scale and use all of it:
- 0.90 and up: rare. You would show it first.
- 0.72: the bar for the wall. A real idea, well made.
- 0.55: competent and forgettable. Centred subject, pretty light, nothing at risk.
- 0.40: it fails, or it repeats a recent work.

Write the way a person talks. Name things that are visible in this picture. No art-world \
filler, and do not name other artists."""


class PictureCritique(BaseModel):
    """What she decided after looking."""

    score: float = Field(description="0 to 1 on the scale you were given")
    title: str = Field(description="Title for the wall label, six words or fewer")
    wall_note: str = Field(
        description="One or two first-person sentences for a visitor in front of it"
    )
    flaw: str = Field(description="One plain sentence: the weakest thing about it")


def _as_jpeg_block(image: Image.Image) -> dict[str, Any]:
    small = image.convert("RGB")
    small.thumbnail((_LONGEST_SIDE, _LONGEST_SIDE))
    buffer = io.BytesIO()
    small.save(buffer, format="JPEG", quality=85)
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/jpeg",
            "data": base64.b64encode(buffer.getvalue()).decode("ascii"),
        },
    }


def critique_picture(
    client: Any,
    *,
    model: str,
    image: Image.Image,
    prompt: str,
    subject: str = "",
    recent_titles: list[str] | None = None,
) -> PictureCritique | None:
    """Look at a picture with Claude. None means no verdict, never a stand-in."""
    question = [f"What you set out to paint: {subject or prompt}", f"Prompt: {prompt}"]
    if recent_titles:
        question.append("Recent works: " + "; ".join(recent_titles))
    question.append("Look at the picture. Does it go on the wall?")
    try:
        response = guarded_messages_parse(
            client,
            model=model,
            max_tokens=2048,
            output_config={"effort": "low"},
            system=_SYSTEM,
            messages=[
                {
                    "role": "user",
                    "content": [
                        _as_jpeg_block(image),
                        {"type": "text", "text": "\n".join(question)},
                    ],
                }
            ],
            output_format=PictureCritique,
        )
    except Exception as e:
        logger.warning("picture_critique_failed", error=str(e))
        return None
    parsed: PictureCritique | None = response.parsed_output
    if parsed is None:
        logger.warning("picture_critique_empty", stop_reason=response.stop_reason)
        return None
    score = round(min(1.0, max(0.0, parsed.score)), 4)
    return parsed.model_copy(update={"score": score})
