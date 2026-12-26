"""Running the exhibition program: proposing, hanging, closing."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ai_artist.intelligence.exhibitions import ExhibitionProgram, ShowProposal
from ai_artist.intelligence.show_runner import (
    drop_angle_and_maybe_close,
    ensure_open_show,
    hang_and_maybe_close,
)

PARSE = "ai_artist.intelligence.show_runner.guarded_messages_parse"


@pytest.fixture
def program(tmp_path):
    return ExhibitionProgram(tmp_path / "exhibitions.json")


def proposal(title="Wet Paint", angles=4):
    return ShowProposal(
        title=title,
        premise="Is it dry yet?",
        wall_text="I touched every one of them.",
        angles=[f"distinct subject {n}" for n in range(angles)],
    )


def says(parsed):
    return SimpleNamespace(parsed_output=parsed, stop_reason="end_turn")


def test_opens_the_show_claude_proposes_and_tells_it_what_to_avoid(program):
    with patch(PARSE, return_value=says(proposal())) as parse:
        show = ensure_open_show(
            program, object(), model="m", mood="bold", resting=["lantern"]
        )

    assert show.title == "Wet Paint"
    asked = parse.call_args.kwargs["messages"][0]["content"]
    assert "lantern" in asked
    assert "bold" in asked


def test_an_open_show_is_kept_without_asking_again(program):
    program.open(proposal("Already Open"))
    with patch(PARSE) as parse:
        assert (
            ensure_open_show(program, object(), model="m", mood="bold").title
            == "Already Open"
        )
    parse.assert_not_called()


@pytest.mark.parametrize(
    "answer",
    [
        {"side_effect": RuntimeError("over budget")},
        {"return_value": says(None)},
        {"return_value": says(proposal(angles=1))},
    ],
)
def test_a_failed_or_thin_proposal_falls_back_to_a_written_show(program, answer):
    with patch(PARSE, **answer):
        show = ensure_open_show(program, object(), model="m", mood="serene")
    assert show.title == "Things Left Running"


def test_too_many_angles_are_cut_to_five(program):
    with patch(PARSE, return_value=says(proposal(angles=9))):
        show = ensure_open_show(program, object(), model="m", mood="serene")
    assert len(show.angles) == 5


def test_a_repeated_title_is_not_reopened(program):
    first = program.open(proposal("Wet Paint"))
    program.close(show_id=first.show_id, closing_note="done")
    with patch(PARSE, return_value=says(proposal("wet paint"))):
        show = ensure_open_show(program, None, model="m", mood="serene")
        assert show.title == "Things Left Running"


def test_the_last_piece_closes_the_show(program):
    show = program.open(proposal(angles=3))
    for n in range(3):
        hang_and_maybe_close(
            program,
            None,
            model="m",
            show_id=show.show_id,
            angle=f"distinct subject {n}",
            artwork_id=str(n),
            image_url=f"/{n}.png",
            title=f"Piece {n}",
            note="",
        )
    assert program.current() is None
    closed = program.past()[0]
    assert len(closed.works) == 3
    assert closed.closing_note


def _drop(program, show, n):
    drop_angle_and_maybe_close(
        program,
        None,
        model="m",
        show_id=show.show_id,
        angle=f"distinct subject {n}",
    )


def test_a_refused_angle_is_left_behind(program):
    show = program.open(proposal(angles=3))
    _drop(program, show, 0)
    assert program.current().next_angle == "distinct subject 1"


def test_a_show_where_everything_was_refused_closes_and_says_so(program):
    show = program.open(proposal(angles=3))
    with patch(PARSE) as parse:
        for n in range(3):
            _drop(program, show, n)
    parse.assert_not_called()
    assert program.current() is None
    assert "turned down everything" in program.past()[0].closing_note


def test_a_full_show_left_open_by_a_restart_is_closed(program):
    show = program.open(proposal(angles=3))
    for n in range(3):
        program.hang(
            show_id=show.show_id,
            angle=f"distinct subject {n}",
            artwork_id=str(n),
            image_url=f"/{n}.png",
            title="",
            note="",
        )
    opened = ensure_open_show(program, None, model="m", mood="serene")
    assert opened.show_id != show.show_id
    assert program.past()[0].show_id == show.show_id


def test_a_repeated_angle_counts_once(program):
    twice = proposal(angles=4)
    twice.angles[1] = twice.angles[0]
    with patch(PARSE, return_value=says(twice)):
        show = ensure_open_show(program, object(), model="m", mood="serene")
    assert len(show.angles) == 3


def _on_the_ballot(program, *picks):
    """Offer three ideas between shows and cast a vote for each pick."""
    program.offer([proposal("A"), proposal("B"), proposal("C")])
    ballot = program.ballot()
    for n, pick in enumerate(picks):
        program.vote(ballot_id=ballot.ballot_id, option=pick, voter=str(n))


def decision(pick, ideas=("D", "E", "F")):
    return SimpleNamespace(
        pick=pick, reply="Not yet.", next_ideas=[proposal(title) for title in ideas]
    )


def test_she_can_overrule_the_visitors_and_says_why(program):
    _on_the_ballot(program, 1, 1, 2)
    with patch(PARSE, return_value=says(decision(3))) as parse:
        show = ensure_open_show(program, object(), model="m", mood="bold")

    asked = parse.call_args.kwargs["messages"][0]["content"]
    assert "2. B (2 votes)" in asked
    assert parse.call_count == 1
    assert (show.title, show.reply) == ("C", "Not yet.")
    assert [line.votes for line in show.ballot_result] == [0, 2, 1]
    assert [idea.title for idea in program.ballot().options] == ["D", "E", "F"]


@pytest.mark.parametrize("answer", [None, decision(0), decision(4)])
def test_without_a_usable_answer_the_visitors_favourite_opens(program, answer):
    _on_the_ballot(program, 1, 1, 2)
    with patch(PARSE, return_value=says(answer)):
        show = ensure_open_show(program, object(), model="m", mood="bold")

    assert show.title == "B"
    assert show.reply
    assert len(program.ballot().options) == 3


def test_thin_and_repeated_ideas_are_replaced_on_the_next_ballot(program):
    _on_the_ballot(program)
    ideas = decision(1, ideas=("A", "D", "d"))
    with patch(PARSE, return_value=says(ideas)):
        ensure_open_show(program, object(), model="m", mood="bold")

    titles = [idea.title for idea in program.ballot().options]
    assert titles[0] == "D"
    assert len(set(titles)) == 3
    assert "A" not in titles


def test_a_show_opened_before_voting_existed_gets_a_ballot(program):
    program.open(proposal("Already Open"))
    with patch(PARSE) as parse:
        ensure_open_show(program, object(), model="m", mood="bold")

    parse.assert_not_called()
    assert len(program.ballot().options) == 3
