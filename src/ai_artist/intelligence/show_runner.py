"""Lumira runs her own exhibitions: she names a show, fills it, and closes it."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from ..core.spend_guard import guarded_messages_parse
from ..utils.logging import get_logger
from .exhibitions import (
    MAX_ANGLES,
    MIN_ANGLES,
    Exhibition,
    ExhibitionProgram,
    ShowProposal,
    fallback_proposal,
)

logger = get_logger(__name__)

_PROPOSE_SYSTEM = """You are Lumira, an artist planning your next exhibition. \
A show is four or five pictures that ask one question from different sides.

A good show has a premise that could fail. Each angle is a concrete scene or form that \
someone could paint: a thing, where it is, and the odd fact about it. No two angles \
share a setting, a subject, a viewpoint or a light. Vary them: one close, one from far \
away, one with a figure or a creature, one almost abstract.

Go somewhere your past shows have not been. Write the way a person talks. No art-world \
filler, and do not name other artists."""

_CLOSE_SYSTEM = """You are Lumira, an artist closing an exhibition. Say what the show \
taught you, what did not work, and what you are leaving behind. Two or three plain \
first-person sentences. Name a picture from the show. No art-world filler."""


class _ClosingNote(BaseModel):
    closing_note: str = Field(description="Two or three first-person sentences")


def _ask(client: Any, *, model: str, system: str, question: str, shape: Any) -> Any:
    """One structured question to Claude. None when no usable answer comes back."""
    if client is None:
        return None
    try:
        response = guarded_messages_parse(
            client,
            model=model,
            max_tokens=2048,
            output_config={"effort": "low"},
            system=system,
            messages=[{"role": "user", "content": question}],
            output_format=shape,
        )
    except Exception as e:
        logger.warning("exhibition_thinking_failed", error=str(e))
        return None
    return response.parsed_output


def _propose(
    client: Any, *, model: str, mood: str, past: list[str], resting: list[str]
) -> ShowProposal | None:
    question = [f"Your mood: {mood}."]
    if past:
        question.append("Shows you have already had: " + "; ".join(past[-12:]))
    if resting:
        question.append(
            "You have painted these too often. Leave them out: " + ", ".join(resting)
        )
    question.append("What is the next show?")
    proposal: ShowProposal | None = _ask(
        client,
        model=model,
        system=_PROPOSE_SYSTEM,
        question="\n".join(question),
        shape=ShowProposal,
    )
    if proposal is None:
        return None
    angles = list(
        dict.fromkeys(angle.strip() for angle in proposal.angles if angle.strip())
    )
    repeated = proposal.title.strip().lower() in {title.lower() for title in past}
    if len(angles) < MIN_ANGLES or not proposal.title.strip() or repeated:
        logger.warning("exhibition_proposal_unusable", title=proposal.title)
        return None
    return proposal.model_copy(update={"angles": angles[:MAX_ANGLES]})


def ensure_open_show(
    program: ExhibitionProgram,
    client: Any,
    *,
    model: str,
    mood: str,
    resting: list[str] | None = None,
) -> Exhibition:
    """The open show, or a new one when the last has closed."""
    # A restart in the middle of a closing leaves a full show open.
    _close_if_full(program, client, model=model)
    show = program.current()
    if show is not None:
        return show
    past = program.used_titles()
    proposal = _propose(
        client, model=model, mood=mood, past=past, resting=resting or []
    )
    try:
        return program.open(proposal or fallback_proposal(past))
    except ValueError:
        # Another session opened one while this one was thinking.
        show = program.current()
        if show is None:
            raise
        return show


def _close_if_full(program: ExhibitionProgram, client: Any, *, model: str) -> None:
    show = program.current()
    if show is None or not show.is_full:
        return
    if not show.works:
        program.close(
            show_id=show.show_id,
            closing_note="I turned down everything I made for this one. "
            "The question was better than my answers.",
        )
        return
    pictures = "\n".join(
        f"- {work.title or 'Untitled'}: {work.note}" for work in show.works
    )
    answer: _ClosingNote | None = _ask(
        client,
        model=model,
        system=_CLOSE_SYSTEM,
        question=(
            f"The show: {show.title}\nIts question: {show.premise}\n"
            f"What hung:\n{pictures}\nPictures you refused: {len(show.refused)}"
        ),
        shape=_ClosingNote,
    )
    program.close(
        show_id=show.show_id,
        closing_note=(
            answer.closing_note
            if answer
            else "The question is still open. "
            "I am taking the show down and starting somewhere else."
        ),
    )


def hang_and_maybe_close(
    program: ExhibitionProgram,
    client: Any,
    *,
    model: str,
    show_id: str,
    angle: str,
    artwork_id: str,
    image_url: str,
    title: str,
    note: str,
) -> None:
    """Hang a finished piece, and close the show when it was the last one."""
    hung = program.hang(
        show_id=show_id,
        angle=angle,
        artwork_id=artwork_id,
        image_url=image_url,
        title=title,
        note=note,
    )
    if not hung:
        logger.info("piece_kept_out_of_show", show_id=show_id, artwork_id=artwork_id)
    _close_if_full(program, client, model=model)


def drop_angle_and_maybe_close(
    program: ExhibitionProgram, client: Any, *, model: str, show_id: str, angle: str
) -> None:
    """Move past an angle whose piece she refused, so one idea cannot stall a show."""
    program.drop_angle(show_id=show_id, angle=angle)
    _close_if_full(program, client, model=model)
