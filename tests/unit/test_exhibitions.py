"""Lumira works in shows: a few pieces, wall text, a closing, then new ground."""

import json

import pytest

from ai_artist.intelligence.exhibitions import (
    FALLBACK_SHOWS,
    ExhibitionProgram,
    ShowProposal,
    fallback_proposals,
)


@pytest.fixture
def program(tmp_path):
    return ExhibitionProgram(tmp_path / "exhibitions.json")


def _proposal(title="Wet Paint", angles=("one", "two", "three")):
    return ShowProposal(
        title=title,
        premise="Surfaces that have not dried.",
        wall_text="I kept touching things too early.",
        angles=list(angles),
    )


def _hang(program, name):
    show = program.current()
    return program.hang(
        show_id=show.show_id,
        angle=show.next_angle,
        artwork_id=name,
        image_url=f"/api/images/file/{name}",
        title=name,
        note="n",
    )


def _close(program, note=""):
    return program.close(show_id=program.current().show_id, closing_note=note)


def test_a_show_fills_angle_by_angle(program):
    program.open(_proposal())
    assert program.current().next_angle == "one"
    _hang(program, "a.png")
    assert program.current().next_angle == "two"
    assert program.current().is_full is False


def test_only_one_show_is_open_at_a_time(program):
    program.open(_proposal())
    with pytest.raises(ValueError, match="already open"):
        program.open(_proposal("Another"))


def test_a_full_show_closes_and_joins_the_past(program):
    program.open(_proposal())
    for name in ("a.png", "b.png", "c.png"):
        _hang(program, name)
    assert program.current().is_full is True
    closed = _close(program, "I am done with wet things.")
    assert closed.closed_at is not None
    assert closed.closing_note == "I am done with wet things."
    assert program.current() is None
    assert [s.title for s in program.past()] == ["Wet Paint"]


def test_shows_are_numbered_in_order(program):
    first = program.open(_proposal(angles=("one", "two", "three")))
    _close(program)
    second = program.open(_proposal("Second"))
    assert (first.number, second.number) == (1, 2)


def test_refusals_stay_with_the_show_and_out_of_the_hang(program):
    opened = program.open(_proposal())
    program.refuse(
        show_id=opened.show_id,
        image_url="/r.webp",
        title="Too tidy",
        reason="Nothing at risk.",
    )
    show = program.current()
    assert show.works == []
    assert show.refused[0].reason == "Nothing at risk."
    assert program.current().next_angle == "one"


def _late(program, show, angle):
    """A piece finished after another session has moved the program on."""
    return program.hang(
        show_id=show.show_id,
        angle=angle,
        artwork_id="late",
        image_url="/late.png",
        title="Late",
        note="",
    )


def test_two_sessions_on_one_angle_hang_one_piece(program):
    show = program.open(_proposal())
    assert _late(program, show, "one") is True
    assert _late(program, show, "one") is False
    assert len(program.current().works) == 1
    assert program.current().next_angle == "two"


def test_a_late_piece_never_lands_in_the_next_show(program):
    first = program.open(_proposal())
    _close(program)
    second = program.open(_proposal("Second"))
    assert _late(program, first, "one") is False
    assert second.works == []


def test_a_late_refusal_leaves_the_next_show_alone(program):
    first = program.open(_proposal())
    _close(program)
    second = program.open(_proposal("Second"))
    program.refuse(show_id=first.show_id, image_url="/r.webp", title="", reason="Flat.")
    program.drop_angle(show_id=first.show_id, angle="one")
    closed_again = program.close(show_id=first.show_id, closing_note="again")
    assert closed_again is None
    assert second.angles == ["one", "two", "three"]
    assert second.refused == []
    assert program.past()[0].refused[0].reason == "Flat."


def test_dropping_an_angle_somebody_painted_keeps_the_painting(program):
    show = program.open(_proposal())
    _late(program, show, "one")
    program.drop_angle(show_id=show.show_id, angle="one")
    assert show.angles == ["one", "two", "three"]


def test_program_survives_a_restart(tmp_path):
    path = tmp_path / "exhibitions.json"
    first = ExhibitionProgram(path)
    first.open(_proposal())
    _hang(first, "a.png")
    again = ExhibitionProgram(path)
    assert again.current().works[0].artwork_id == "a.png"


def test_a_damaged_file_is_kept_aside_not_overwritten(tmp_path):
    path = tmp_path / "exhibitions.json"
    path.write_text("{not json")
    program = ExhibitionProgram(path)
    assert program.current() is None
    program.open(_proposal())
    assert json.loads(path.read_text())["shows"][0]["title"] == "Wet Paint"
    assert (tmp_path / "exhibitions.json.damaged").read_text() == "{not json"


def test_fallback_goes_somewhere_new_until_every_idea_is_used():
    used: list[str] = []
    for _ in FALLBACK_SHOWS:
        used.append(fallback_proposals(used)[0].title)
    assert len(set(used)) == len(FALLBACK_SHOWS)
    assert fallback_proposals(used)[0].title == used[0]


def test_fallback_shows_are_complete_and_distinct():
    for show in FALLBACK_SHOWS:
        assert 4 <= len(show.angles) <= 5
        assert len(set(show.angles)) == len(show.angles)
        assert len(show.title.split()) <= 6


def _ballot(program):
    program.offer([_proposal("First"), _proposal("Second")])
    return program.ballot()


def test_a_visitor_has_one_vote_and_can_change_it(program):
    ballot = _ballot(program)
    program.vote(ballot_id=ballot.ballot_id, option=0, voter="a")
    program.vote(ballot_id=ballot.ballot_id, option=0, voter="b")
    after = program.vote(ballot_id=ballot.ballot_id, option=1, voter="a")

    assert [line.votes for line in after.tally()] == [1, 1]
    assert after.choice_of("a") == 1
    assert after.choice_of("nobody") is None


def test_a_vote_on_a_finished_ballot_or_a_missing_idea_does_not_count(program):
    old = _ballot(program)
    new = _ballot(program)

    assert program.vote(ballot_id=old.ballot_id, option=0, voter="a") is None
    for option in (-1, 2):
        with pytest.raises(ValueError, match="No such idea"):
            program.vote(ballot_id=new.ballot_id, option=option, voter="a")
    assert program.ballot().votes == {}


def test_voters_are_never_written_down_and_votes_survive_a_restart(tmp_path):
    path = tmp_path / "exhibitions.json"
    program = ExhibitionProgram(path)
    ballot = _ballot(program)
    program.vote(ballot_id=ballot.ballot_id, option=1, voter="203.0.113.9")

    assert "203.0.113.9" not in path.read_text()
    assert ExhibitionProgram(path).ballot().choice_of("203.0.113.9") == 1


def test_a_full_ballot_still_lets_voters_change_their_mind(program, monkeypatch):
    monkeypatch.setattr("ai_artist.intelligence.exhibitions.MAX_VOTERS", 1)
    ballot = _ballot(program)
    program.vote(ballot_id=ballot.ballot_id, option=0, voter="a")
    program.vote(ballot_id=ballot.ballot_id, option=0, voter="b")
    after = program.vote(ballot_id=ballot.ballot_id, option=1, voter="a")

    assert [line.votes for line in after.tally()] == [0, 1]


def test_opening_a_show_forgets_the_voters_and_keeps_the_count(tmp_path):
    path = tmp_path / "exhibitions.json"
    program = ExhibitionProgram(path)
    ballot = _ballot(program)
    voted = program.vote(ballot_id=ballot.ballot_id, option=1, voter="a")
    key = next(iter(voted.votes))
    program.open(
        voted.options[0], ballot_result=voted.tally(), next_ideas=[_proposal("Third")]
    )

    assert key not in path.read_text()
    assert [line.votes for line in program.current().ballot_result] == [0, 1]
    assert [idea.title for idea in program.ballot().options] == ["Third"]


def test_a_file_from_before_voting_still_loads(tmp_path):
    path = tmp_path / "exhibitions.json"
    path.write_text('{"shows": [{"number": 1, "title": "Old", "angles": ["one"]}]}')
    program = ExhibitionProgram(path)

    assert program.show(1).title == "Old"
    assert program.show(2) is None
    assert program.ballot() is None
