"""Run the e4a8b1c6d2f9 backfill against a real SQLite file."""

import importlib.util
import json
from pathlib import Path

import sqlalchemy as sa
from alembic.command import upgrade
from alembic.config import Config

from ai_artist.personality.moods import Mood

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "alembic/versions/20261215_1200_mood_in_generation_params.py"


def _config(db_path: Path) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    cfg.attributes["configure_logger"] = False
    return cfg


def test_moods_match_the_enum():
    spec = importlib.util.spec_from_file_location("mig", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert {m.value for m in Mood} == module.MOODS


def test_backfill_fills_only_unambiguous_rows(tmp_path, monkeypatch):
    db_path = tmp_path / "m.db"
    # alembic/env.py lets DATABASE_URL override the configured URL.
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    cfg = _config(db_path)
    upgrade(cfg, "d7f2c9a41b83")

    rows = {
        "missing": ({"steps": 30}, ["serene", "harbor", "ink", "user_request"]),
        "present": ({"mood": "bold"}, ["serene", "x"]),
        "two_moods": ({}, ["serene", "bold"]),
        "no_mood_tag": ({}, ["harbor"]),
        "null_params": (None, ["chaotic", "reference"]),
        "json_null": ("null", ["playful"]),
        "malformed": ('{"steps":30', ["serene"]),
        "not_object": ("[]", ["serene"]),
    }
    engine = sa.create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        for name, (params, tags) in rows.items():
            conn.execute(
                sa.text(
                    "INSERT INTO generated_images "
                    "(filename, prompt, model_id, status, generation_params, tags, "
                    "is_featured, is_public, created_at) VALUES "
                    "(:f, 'p', 'm', 'curated', :g, :t, 0, 1, CURRENT_TIMESTAMP)"
                ),
                {
                    "f": name,
                    "g": (
                        params
                        if params is None or isinstance(params, str)
                        else json.dumps(params)
                    ),
                    "t": json.dumps(tags),
                },
            )

    upgrade(cfg, "head")

    with engine.connect() as conn:
        raw = dict(
            conn.execute(
                sa.text("SELECT filename, generation_params FROM generated_images")
            ).fetchall()
        )
    engine.dispose()
    got = {f: json.loads(g) for f, g in raw.items() if f not in {"malformed"}}

    assert got["missing"] == {"steps": 30, "mood": "serene"}
    assert got["present"] == {"mood": "bold"}
    assert got["two_moods"] == {}
    assert got["no_mood_tag"] == {}
    assert got["null_params"] == {"mood": "chaotic"}
    assert got["json_null"] == {"mood": "playful"}
    assert raw["malformed"] == '{"steps":30'
    assert got["not_object"] == []
