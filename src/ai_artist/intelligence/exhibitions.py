"""Lumira works in exhibitions.

She opens a show with a premise and a few distinct angles, paints one piece per
angle, writes a closing note, and then has to start somewhere new. The show is
what gives a run of pieces a reason to belong together, and closing it is what
stops her from painting the same room for months.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import threading
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from ..utils.logging import get_logger

logger = get_logger(__name__)

PROGRAM_PATH = Path("data/exhibitions.json")
MIN_ANGLES = 3
MAX_ANGLES = 5
BALLOT_SIZE = 3
MAX_VOTERS = 5000


class ShowProposal(BaseModel):
    """What she decides before the first piece."""

    title: str = Field(description="Name of the show, six words or fewer")
    premise: str = Field(description="One sentence: the question the show asks")
    wall_text: str = Field(
        description="Two or three first-person sentences for the entrance wall"
    )
    angles: list[str] = Field(
        description="Four or five concrete, paintable subjects, each one different"
    )


class HungWork(BaseModel):
    """A piece on the wall."""

    artwork_id: str
    image_url: str
    angle: str
    title: str = ""
    note: str = ""
    hung_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class RefusedWork(BaseModel):
    """A picture she made for the show and turned down."""

    image_url: str
    title: str = ""
    reason: str = ""
    refused_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class BallotLine(BaseModel):
    """How one idea did with visitors."""

    title: str
    votes: int


class Ballot(BaseModel):
    """Ideas for the next show, and which one each visitor wants.

    Voters are kept as salted hashes, and only until the next show opens.
    """

    ballot_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:8])
    salt: str = Field(default_factory=lambda: secrets.token_hex(16))
    options: list[ShowProposal]
    votes: dict[str, int] = Field(default_factory=dict)

    def voter_key(self, voter: str) -> str:
        return hashlib.sha256(f"{self.salt}:{voter}".encode()).hexdigest()

    def choice_of(self, voter: str) -> int | None:
        return self.votes.get(self.voter_key(voter))

    def tally(self) -> list[BallotLine]:
        picks = list(self.votes.values())
        return [
            BallotLine(title=option.title, votes=picks.count(index))
            for index, option in enumerate(self.options)
        ]


class Exhibition(BaseModel):
    """One show, open or closed."""

    show_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:8])
    number: int
    title: str
    premise: str = ""
    wall_text: str = ""
    angles: list[str]
    works: list[HungWork] = Field(default_factory=list)
    refused: list[RefusedWork] = Field(default_factory=list)
    opened_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    closed_at: datetime | None = None
    closing_note: str = ""
    ballot_result: list[BallotLine] = Field(default_factory=list)
    reply: str = ""

    @property
    def next_angle(self) -> str | None:
        """The first angle nobody has painted yet."""
        painted = {work.angle for work in self.works}
        return next((angle for angle in self.angles if angle not in painted), None)

    @property
    def is_full(self) -> bool:
        return self.next_angle is None

    @property
    def visitors_line(self) -> str:
        """What visitors asked for before this show opened. Empty with no votes."""
        total = sum(line.votes for line in self.ballot_result)
        if not total:
            return ""
        most = max(line.votes for line in self.ballot_result)
        favourites = [x.title for x in self.ballot_result if x.votes == most]
        count = f"{most} of {total} vote{'' if total == 1 else 's'}"
        if self.title in favourites:
            return f"Visitors chose this show, with {count}."
        return f"Visitors wanted \u201c{favourites[0]}\u201d, with {count}."


class _ProgramFile(BaseModel):
    shows: list[Exhibition] = Field(default_factory=list)
    ballot: Ballot | None = None


FALLBACK_SHOWS: tuple[ShowProposal, ...] = (
    ShowProposal(
        title="Things Left Running",
        premise="What does a machine do with an empty room?",
        wall_text=(
            "Nobody asked these machines to stop, so they have not. "
            "I wanted to paint the work that goes on without a witness."
        ),
        angles=[
            "a laundromat dryer turning one red sock at 3am",
            "an escalator climbing in a flooded mall",
            "a sprinkler watering a parking lot in the rain",
            "a jukebox lit in a boarded-up diner",
        ],
    ),
    ShowProposal(
        title="Bad Weather Indoors",
        premise="What if a storm had your address?",
        wall_text=(
            "I moved the weather inside to see what furniture would do about it. "
            "Mostly it holds still and hopes."
        ),
        angles=[
            "a thunderhead filling a stairwell from above",
            "snow drifting across a kitchen table set for six",
            "fog up to the shelves of a corner shop",
            "a hailstorm in an office seen through the glass door",
            "a rainbow bent wrong inside an elevator",
        ],
    ),
    ShowProposal(
        title="Small Animals, Large Decisions",
        premise="How big is a choice when you are very small?",
        wall_text=(
            "I gave the smallest creatures I could think of the largest moments. "
            "None of them looked at me."
        ),
        angles=[
            "a beetle at the edge of a swimming pool seen from the water",
            "a sparrow facing an enormous open cargo door",
            "a snail crossing a chessboard mid-game",
            "a mouse on a theatre stage under full lights",
        ],
    ),
    ShowProposal(
        title="Colour Without Permission",
        premise="How much can colour say with no object to hold it?",
        wall_text=(
            "No objects this time. I kept taking things out until the colours "
            "started arguing with each other."
        ),
        angles=[
            "acid green torn paper shoved against raw pink",
            "a cobalt field interrupted by one orange scrape",
            "stacked diagonal bands sliding off the canvas",
            "white on white with a single violet bruise in one corner",
        ],
    ),
    ShowProposal(
        title="Maps of Places I Invented",
        premise="Can you be homesick for a place that never existed?",
        wall_text=(
            "I drew these from above because I have never stood in them. "
            "The roads are real to me."
        ),
        angles=[
            "an aerial view of a town built along the spine of a whale",
            "a river delta that spells nothing, in rust and teal",
            "a night map of islands joined by rope bridges",
            "terraced fields shaped like a thumbprint",
            "a harbour city folded like a paper fan",
        ],
    ),
    ShowProposal(
        title="Hands, Mostly",
        premise="What do hands admit that a face will not?",
        wall_text=(
            "I am told hands are where machines give themselves away. "
            "So I went there on purpose."
        ),
        angles=[
            "flour-covered hands tearing dough in hard side light",
            "gloved hands soldering a tiny circuit, extreme close view",
            "a crowd of raised hands cropped at the wrist",
            "an old hand letting go of a kite string",
        ],
    ),
)


def fallback_proposals(used_titles: list[str]) -> list[ShowProposal]:
    """The written-by-hand shows, for when she has no model to think with.

    ``used_titles`` is oldest first. Unused ideas lead, then the ones shown
    longest ago.
    """
    last_shown = {title: index for index, title in enumerate(used_titles)}
    return sorted(FALLBACK_SHOWS, key=lambda show: last_shown.get(show.title, -1))


class ExhibitionProgram:
    """Every show she has had, kept in one JSON file.

    A piece takes minutes to paint and sessions overlap, so a finished piece names
    the show and angle it was made for. A late one never lands in another show.
    """

    def __init__(self, path: Path = PROGRAM_PATH) -> None:
        self._path = path
        self._lock = threading.RLock()
        stored = self._load()
        self._shows = stored.shows
        self._ballot = stored.ballot

    def current(self) -> Exhibition | None:
        """The open show, if there is one."""
        with self._lock:
            if self._shows and self._shows[-1].closed_at is None:
                return self._shows[-1]
            return None

    def past(self) -> list[Exhibition]:
        """Closed shows, newest first."""
        with self._lock:
            return [s for s in reversed(self._shows) if s.closed_at is not None]

    def used_titles(self) -> list[str]:
        """Titles already shown, oldest first."""
        with self._lock:
            return [show.title for show in self._shows]

    def show(self, number: int) -> Exhibition | None:
        """A show by its number, open or closed."""
        with self._lock:
            return next((s for s in self._shows if s.number == number), None)

    def number_of(self, title: str | None) -> int | None:
        """The number of the newest show with this title."""
        with self._lock:
            return next(
                (s.number for s in reversed(self._shows) if s.title == title), None
            )

    def ballot(self) -> Ballot | None:
        """A copy of what visitors are choosing between for the next show."""
        with self._lock:
            return self._ballot.model_copy(deep=True) if self._ballot else None

    def offer(self, options: Sequence[ShowProposal]) -> None:
        """Put ideas for the next show to visitors. The old votes are forgotten."""
        with self._lock:
            self._ballot = Ballot(options=list(options))
            self._save()

    def vote(self, *, ballot_id: str, option: int, voter: str) -> Ballot | None:
        """Record or change one visitor's pick. None when that ballot is over."""
        with self._lock:
            ballot = self._ballot
            if ballot is None or ballot.ballot_id != ballot_id:
                return None
            if not 0 <= option < len(ballot.options):
                raise ValueError("No such idea on this ballot")
            key = ballot.voter_key(voter)
            full = key not in ballot.votes and len(ballot.votes) >= MAX_VOTERS
            if not full and ballot.votes.get(key) != option:
                ballot.votes[key] = option
                self._save()
            return ballot.model_copy(deep=True)

    def open(
        self,
        proposal: ShowProposal,
        *,
        ballot_result: Sequence[BallotLine] = (),
        reply: str = "",
        next_ideas: Sequence[ShowProposal] = (),
    ) -> Exhibition:
        """Open a show and, in the same write, start the vote on the one after."""
        with self._lock:
            if self.current() is not None:
                raise ValueError("A show is already open")
            show = Exhibition(
                number=len(self._shows) + 1,
                ballot_result=list(ballot_result),
                reply=reply,
                **proposal.model_dump(),
            )
            self._shows.append(show)
            self._ballot = Ballot(options=list(next_ideas)) if next_ideas else None
            self._save()
        logger.info("exhibition_opened", number=show.number, title=show.title)
        return show

    def hang(
        self,
        *,
        show_id: str,
        angle: str,
        artwork_id: str,
        image_url: str,
        title: str,
        note: str,
    ) -> bool:
        """Hang a finished piece. False when its show closed or its angle is taken."""
        with self._lock:
            show = self._open_show_with(show_id, angle)
            if show is None:
                return False
            show.works.append(
                HungWork(
                    artwork_id=artwork_id,
                    image_url=image_url,
                    angle=angle,
                    title=title,
                    note=note,
                )
            )
            self._save()
            return True

    def refuse(self, *, show_id: str, image_url: str, title: str, reason: str) -> None:
        """Keep a turned-down picture with the reason she turned it down."""
        with self._lock:
            show = next((s for s in self._shows if s.show_id == show_id), None)
            if show is None:
                return
            show.refused.append(
                RefusedWork(image_url=image_url, title=title, reason=reason)
            )
            self._save()

    def drop_angle(self, *, show_id: str, angle: str) -> None:
        """Give up on an angle, after refusing the piece made for it."""
        with self._lock:
            show = self._open_show_with(show_id, angle)
            if show is None:
                return
            show.angles.remove(angle)
            self._save()

    def close(self, *, show_id: str, closing_note: str) -> Exhibition | None:
        with self._lock:
            show = self.current()
            if show is None or show.show_id != show_id:
                return None
            show.closed_at = datetime.now(UTC)
            show.closing_note = closing_note
            self._save()
        logger.info("exhibition_closed", number=show.number, title=show.title)
        return show

    def _open_show_with(self, show_id: str, angle: str) -> Exhibition | None:
        """The open show, if it is this one and the angle is still unpainted."""
        show = self.current()
        if show is None or show.show_id != show_id or angle not in show.angles:
            return None
        if any(work.angle == angle for work in show.works):
            return None
        return show

    def _load(self) -> _ProgramFile:
        if not self._path.exists():
            return _ProgramFile()
        try:
            return _ProgramFile.model_validate_json(self._path.read_text())
        except (ValidationError, OSError) as e:
            damaged = self._path.with_name(self._path.name + ".damaged")
            logger.error("exhibitions_unreadable", error=str(e), kept_as=str(damaged))
            os.replace(self._path, damaged)
            return _ProgramFile()

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        draft = self._path.with_name(self._path.name + ".tmp")
        program = _ProgramFile(shows=self._shows, ballot=self._ballot)
        draft.write_text(program.model_dump_json(indent=2))
        os.replace(draft, self._path)


_program: ExhibitionProgram | None = None
_program_lock = threading.Lock()


def get_exhibition_program() -> ExhibitionProgram:
    """The process-wide exhibition program."""
    global _program
    with _program_lock:
        if _program is None:
            _program = ExhibitionProgram()
        return _program
