"""mood_in_generation_params

The user-request and reference studio pipelines wrote the mood only into
``tags``, never into ``generation_params``. Both gallery mood filters read
``generation_params.mood``, so those pieces never appeared under ``?mood=``.
The writers are fixed; this moves the existing rows over.

A row is filled in only when ``generation_params`` has no mood and exactly one
of its tags is a mood name. A row with zero or several mood tags is left
alone rather than guessed at.

Revision ID: e4a8b1c6d2f9
Revises: d7f2c9a41b83
Create Date: 2026-12-15 12:00:00.000000

"""

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e4a8b1c6d2f9"
down_revision: str | None = "d7f2c9a41b83"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# ai_artist.personality.moods.Mood values, spelled out for the same reason as
# in d7f2c9a41b83: the migration describes the data as it was when written.
MOODS = frozenset(
    {
        "contemplative",
        "chaotic",
        "melancholic",
        "energized",
        "rebellious",
        "serene",
        "restless",
        "playful",
        "introspective",
        "bold",
    }
)


_UNREADABLE = object()


def _load(value: object) -> object:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return _UNREADABLE
    return value


def upgrade() -> None:
    connection = op.get_bind()
    rows = connection.execute(
        sa.text("SELECT id, generation_params, tags FROM generated_images")
    ).fetchall()

    for row_id, generation_params, tags in rows:
        params = _load(generation_params)
        # SQL NULL and JSON null start empty. Anything else that is not an
        # object (malformed text, a list, false) is kept as it is, never
        # overwritten.
        if params is None:
            params = {}
        if not isinstance(params, dict) or params.get("mood"):
            continue
        tag_list = _load(tags)
        if not isinstance(tag_list, list):
            continue
        moods = {t for t in tag_list if isinstance(t, str) and t in MOODS}
        if len(moods) != 1:
            continue
        params["mood"] = moods.pop()
        connection.execute(
            sa.text(
                "UPDATE generated_images SET generation_params = :params "
                "WHERE id = :id"
            ),
            {"params": json.dumps(params), "id": row_id},
        )


def downgrade() -> None:
    # Not reversible: a filled-in mood is indistinguishable from one the
    # generator wrote. The mood also stays in tags, so leaving it costs nothing.
    pass
