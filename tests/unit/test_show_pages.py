"""Voting on the next show, the page for each show, and the feed."""

import xml.etree.ElementTree as ET
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ai_artist.intelligence.exhibitions import (
    ShowProposal,
    get_exhibition_program,
)
from ai_artist.web.app import app
from ai_artist.web.rate_limit import client_network

ATOM = {"a": "http://www.w3.org/2005/Atom"}


def _idea(title):
    return ShowProposal(
        title=title,
        premise=f"What is {title}?",
        wall_text="I looked <twice> & left.",
        angles=[f"secret {title} one", "secret two", "secret three"],
    )


@pytest.fixture
def program():
    program = get_exhibition_program()
    program.open(_idea("Wet Paint"), next_ideas=[_idea("Salt"), _idea("Rust")])
    return program


@pytest.fixture
def client():
    return TestClient(app)


def _hang(program, title="A <Door>"):
    show = program.current()
    program.hang(
        show_id=show.show_id,
        angle=show.next_angle,
        artwork_id="1",
        image_url="/api/images/file/door.png",
        title=title,
        note="It was already open.",
    )


def test_counts_stay_hidden_until_you_vote(program, client):
    before = client.get("/api/lumira/exhibitions").json()["ballot"]
    assert [idea["title"] for idea in before["ideas"]] == ["Salt", "Rust"]
    assert (before["yours"], before["votes"]) == (None, None)

    vote = {"ballot_id": before["ballot_id"], "option": 1}
    after = client.post("/api/lumira/exhibitions/vote", json=vote)

    assert after.status_code == 200
    assert (after.json()["yours"], after.json()["votes"]) == (1, [0, 1])
    assert client.get("/api/lumira/exhibitions").json()["ballot"] == after.json()


def test_a_new_session_does_not_buy_a_second_vote(program, client):
    vote = {"ballot_id": program.ballot().ballot_id, "option": 0}
    for session in ("one", "two"):
        client.post(
            "/api/lumira/exhibitions/vote",
            json=vote,
            headers={"X-Gallery-Session": session, "X-Forwarded-For": session},
        )
    assert [line.votes for line in program.ballot().tally()] == [1, 0]


def test_neither_voters_nor_plans_reach_the_public(program, client):
    ballot = program.ballot()
    client.post(
        "/api/lumira/exhibitions/vote",
        json={"ballot_id": ballot.ballot_id, "option": 0},
    )
    key = next(iter(program.ballot().votes))
    public = [
        client.get(path).text
        for path in ("/api/lumira/exhibitions", "/shows/1", "/feed.xml")
    ]
    for text in public:
        assert key not in text
        assert ballot.salt not in text
        assert "secret" not in text


@pytest.mark.parametrize(
    ("change", "status"),
    [({"ballot_id": "gone"}, 409), ({"option": 2}, 422), ({"option": -1}, 422)],
)
def test_a_vote_that_cannot_count_is_refused(program, client, change, status):
    vote = {"ballot_id": program.ballot().ballot_id, "option": 0} | change
    response = client.post("/api/lumira/exhibitions/vote", json=vote)
    assert response.status_code == status
    assert program.ballot().votes == {}


def test_one_ipv6_subscriber_is_one_voter():
    def network(host):
        return client_network(
            SimpleNamespace(client=SimpleNamespace(host=host), headers={})
        )

    assert network("2001:db8:1:2::1") == network("2001:db8:1:2:ffff::9")
    assert network("2001:db8:1:2::1") != network("2001:db8:1:3::1")
    assert network("203.0.113.9") == "203.0.113.9"


def test_a_show_has_its_own_page(program, client):
    _hang(program)
    page = client.get("/shows/1")

    assert page.status_code == 200
    assert "Wet Paint" in page.text
    assert "A &lt;Door&gt;" in page.text
    assert "<Door>" not in page.text
    assert (
        'property="og:image" content="http://testserver/api/images/file/door.png"'
        in page.text
    )
    assert "http://testserver/shows/1" in client.get("/sitemap.xml").text


def test_the_page_says_what_visitors_wanted_and_what_she_answered(program, client):
    program.vote(ballot_id=program.ballot().ballot_id, option=1, voter="a")
    program.close(show_id=program.current().show_id, closing_note="Done.")
    ballot = program.ballot()
    program.open(
        ballot.options[0], ballot_result=ballot.tally(), reply="Rust can wait."
    )
    page = client.get("/shows/2").text

    assert "Visitors wanted “Rust”, with 1 of 1 vote. Rust can wait." in page
    assert 'href="/shows/1"' in page


@pytest.mark.parametrize("number", [0, 2, 999])
def test_a_show_that_never_happened_is_a_404(program, client, number):
    assert client.get(f"/shows/{number}").status_code == 404


def test_the_feed_is_valid_and_newest_first(program, client):
    _hang(program)
    program.close(show_id=program.current().show_id, closing_note="Done.")
    response = client.get("/feed.xml")
    entries = ET.fromstring(response.text).findall("a:entry", ATOM)
    ids = [entry.findtext("a:id", namespaces=ATOM) for entry in entries]

    assert response.headers["content-type"].startswith("application/atom+xml")
    assert [entry.findtext("a:title", namespaces=ATOM) for entry in entries] == [
        "Closed: Wet Paint",
        "A <Door>",
        "Now showing: Wet Paint",
    ]
    assert len(set(ids)) == 3


def test_an_empty_feed_is_still_a_feed(client):
    assert ET.fromstring(client.get("/feed.xml").text).findall("a:entry", ATOM) == []
