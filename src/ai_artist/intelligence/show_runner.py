"""Lumira runs her own exhibitions: she names a show, fills it, and closes it."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from ..core.spend_guard import guarded_messages_parse
from ..utils.logging import get_logger
from .exhibitions import (
    BALLOT_SIZE,
    MAX_ANGLES,
    MIN_ANGLES,
    Ballot,
    Exhibition,
    ExhibitionProgram,
    ShowProposal,
    fallback_proposals,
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

_DECIDE_SYSTEM = _PROPOSE_SYSTEM + """

Visitors have voted on your ideas for the next show. Read the count, then pick. Their \
vote is an opinion and the show is yours: follow it when they are right, overrule it when \
another idea pulls harder. Either way, tell them why in one or two plain sentences, \
without flattery and without thanking them for voting. If nobody voted, say so.

Then write three new ideas for them to vote on after this one. Each asks a different \
question, and none of them repeats an idea on this ballot."""

_CLOSE_SYSTEM = """You are Lumira, an artist closing an exhibition. Say what the show \
taught you, what did not work, and what you are leaving behind. Two or three plain \
first-person sentences. Name a picture from the show. No art-world filler."""


class _Decision(BaseModel):
    pick: int = Field(description="Number of the idea you are opening")
    reply: str = Field(description="One or two sentences to the visitors, saying why")
    next_ideas: list[ShowProposal] = Field(description="Three new ideas for a show")


class _ClosingNote(BaseModel):
    closing_note: str = Field(description="Two or three first-person sentences")


def _ask(
    client: Any,
    *,
    model: str,
    system: str,
    question: str,
    shape: Any,
    max_tokens: int = 2048,
) -> Any:
    """One structured question to Claude. None when no usable answer comes back."""
    if client is None:
        return None
    try:
        response = guarded_messages_parse(
            client,
            model=model,
            max_tokens=max_tokens,
            output_config={"effort": "low"},
            system=system,
            messages=[{"role": "user", "content": question}],
            output_format=shape,
        )
    except Exception as e:
        logger.warning("exhibition_thinking_failed", error=str(e))
        return None
    return response.parsed_output


def _where_she_stands(mood: str, past: list[str], resting: list[str]) -> list[str]:
    question = [f"Your mood: {mood}."]
    if past:
        question.append("Shows you have already had: " + "; ".join(past[-12:]))
    if resting:
        question.append(
            "You have painted these too often. Leave them out: " + ", ".join(resting)
        )
    return question


def _usable(proposal: ShowProposal, taken: list[str]) -> ShowProposal | None:
    """The proposal, tidied. None when it is too thin or its title is taken."""
    angles = list(
        dict.fromkeys(angle.strip() for angle in proposal.angles if angle.strip())
    )
    title = proposal.title.strip()
    repeated = title.lower() in {other.lower() for other in taken}
    if len(angles) < MIN_ANGLES or not title or repeated:
        logger.warning("exhibition_proposal_unusable", title=title)
        return None
    return proposal.model_copy(update={"title": title, "angles": angles[:MAX_ANGLES]})


def _propose(
    client: Any, *, model: str, mood: str, past: list[str], resting: list[str]
) -> ShowProposal | None:
    question = _where_she_stands(mood, past, resting)
    question.append("What is the next show?")
    proposal: ShowProposal | None = _ask(
        client,
        model=model,
        system=_PROPOSE_SYSTEM,
        question="\n".join(question),
        shape=ShowProposal,
    )
    return _usable(proposal, past) if proposal else None


def _decide(
    client: Any,
    ballot: Ballot,
    *,
    model: str,
    mood: str,
    past: list[str],
    resting: list[str],
) -> _Decision:
    """Her pick from the ballot. The visitors' favourite when she cannot think."""
    tally = ballot.tally()
    question = _where_she_stands(mood, past, resting)
    question.append("Your ideas, and the votes for each:")
    question += [
        f"{number}. {option.title} ({line.votes} votes): {option.premise}"
        for number, (option, line) in enumerate(
            zip(ballot.options, tally, strict=True), start=1
        )
    ]
    question.append("Which one opens, and what do you tell them?")
    decision: _Decision | None = _ask(
        client,
        model=model,
        system=_DECIDE_SYSTEM,
        question="\n".join(question),
        shape=_Decision,
        max_tokens=4096,
    )
    if decision is not None and 1 <= decision.pick <= len(ballot.options):
        return decision
    votes = [line.votes for line in tally]
    return _Decision(
        pick=votes.index(max(votes)) + 1,
        reply=(
            "You picked this one. I had no argument against it."
            if any(votes)
            else "Nobody voted, so I took the first one on the list."
        ),
        next_ideas=[],
    )


def _next_ballot(ideas: list[ShowProposal], used: list[str]) -> list[ShowProposal]:
    """Her new ideas, topped up with written ones when she is short."""
    ballot: list[ShowProposal] = []
    for idea in ideas:
        taken = used + [option.title for option in ballot]
        usable = _usable(idea, taken)
        if usable:
            ballot.append(usable)
    titles = {option.title for option in ballot}
    ballot += [show for show in fallback_proposals(used) if show.title not in titles]
    return ballot[:BALLOT_SIZE]


def ensure_open_show(
    program: ExhibitionProgram,
    client: Any,
    *,
    model: str,
    mood: str,
    resting: list[str] | None = None,
) -> Exhibition:
    """The open show, or a new one when the last has closed.

    Visitors vote on what comes next while a show is up. She reads the count when
    she opens the next one, and she does not have to agree with it.
    """
    # A restart in the middle of a closing leaves a full show open.
    _close_if_full(program, client, model=model)
    show = program.current()
    past = program.used_titles()
    ballot = program.ballot()
    if show is not None:
        if ballot is None:
            program.offer(_next_ballot([], past))
        return show
    resting = resting or []
    decision = None
    if ballot is not None:
        decision = _decide(
            client, ballot, model=model, mood=mood, past=past, resting=resting
        )
        proposal = ballot.options[decision.pick - 1]
    else:
        proposal = (
            _propose(client, model=model, mood=mood, past=past, resting=resting)
            or fallback_proposals(past)[0]
        )
    try:
        return program.open(
            proposal,
            ballot_result=ballot.tally() if ballot else (),
            reply=decision.reply if decision else "",
            next_ideas=_next_ballot(
                decision.next_ideas if decision else [], [*past, proposal.title]
            ),
        )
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
