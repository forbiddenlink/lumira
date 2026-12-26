"""Studio session: hypothesis before paint, critique after the picture exists.

Concept critique already happens in ``ArtistCritic``. This module is the
missing inner loop — Lumira looks at the finished work (score, slop, repetition)
and either keeps it or takes one more pass. Inspired by Botto's 2025/26
creative-reasoning engine, kept small and spend-aware (max one retry).
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Literal

from ..utils.logging import get_logger

logger = get_logger(__name__)

SessionMode = Literal[
    "introspective",
    "novelty",
    "continuation",
    "mashup",
    "surprise",
]

KEEP_THRESHOLD = 0.72
MAX_RETRIES = 1
# Below this, no drive is loud enough to set the session.
QUIET_DRIVE = 0.35
MAX_CONTINUATIONS = 2
# How much quieter a mode gets for each recent use, newest first.
_RECENT_MODE_PENALTY = (0.4, 0.3, 0.2, 0.1)
# Even a deliberate continuation is habit once a subject is this common.
MAX_SUBJECT_RUN = 3
SAME_SUBJECT_OVERLAP = 0.5

_MODE_DRIVES: dict[SessionMode, tuple[str, ...]] = {
    "continuation": ("series_continuation", "thematic_continuation"),
    "novelty": ("novelty",),
    "mashup": ("exploration",),
    "introspective": ("emotional_expression",),
    "surprise": ("mastery", "recognition"),
}

# Words that carry grammar or craft, not subject matter.
_COMMON_WORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "but",
        "by",
        "for",
        "from",
        "has",
        "have",
        "her",
        "his",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "like",
        "more",
        "most",
        "no",
        "not",
        "of",
        "off",
        "on",
        "one",
        "only",
        "or",
        "out",
        "over",
        "own",
        "she",
        "so",
        "some",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "they",
        "this",
        "through",
        "to",
        "too",
        "two",
        "under",
        "up",
        "very",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "will",
        "with",
        "within",
        "without",
        "against",
        "across",
        "along",
        "around",
        "behind",
        "below",
        "beneath",
        "beside",
        "between",
        "beyond",
        "each",
        "every",
        "just",
        "still",
        "toward",
        "towards",
        "again",
        "almost",
        "another",
        "both",
        "half",
        "single",
        "thin",
        "small",
        "large",
        "deep",
        "color",
        "colour",
        "light",
        "shadow",
        "painting",
        "paint",
        "painted",
        "image",
        "style",
        "composition",
        "scene",
        "background",
        "foreground",
        "texture",
        "soft",
        "quiet",
        "subtle",
        "medium",
        "oil",
        "canvas",
    ]
)

# Stacked marketing tokens that make a prompt look like generic "AI slop"
_SLOP_MARKERS = (
    "trending on artstation",
    "ultra detailed",
    "ultra-detailed",
    "highly detailed",
    "award-winning",
    "award winning",
    "best quality",
    "cinematic lighting",
    "unreal engine",
    "octane render",
    "masterpiece",
    "8k",
    "4k",
    "uhd",
)

_MOOD_CRAFT: dict[str, str] = {
    "contemplative": "quiet negative space, one decisive focal point",
    "chaotic": "fractured rhythm, colliding marks, controlled accident",
    "melancholic": "muted temperature, long shadow, withheld light",
    "energized": "kinetic composition, saturated contrast, forward motion",
    "rebellious": "off-axis crop, raw surface, refusal of polish",
    "serene": "slow gradients, even breath, uncluttered plane",
    "restless": "overlapping layers, unresolved edge, visual itch",
    "playful": "unexpected scale, a sly color joke, lightness",
    "introspective": "inward symbol, private geometry, dim interior",
    "bold": "one large gesture, high contrast, no apology",
}


@dataclass(frozen=True)
class StudioVerdict:
    """Whether the finished picture is good enough to keep."""

    keep: bool
    score: float | None
    critic_note: str
    reason: str
    compared_to: tuple[str, ...] = ()

    @property
    def should_retry(self) -> bool:
        """True when she should generate one more time."""
        return not self.keep


def drives_for_mode(mode: SessionMode) -> tuple[str, ...]:
    """The desire-engine drives that a session in ``mode`` gives voice to."""
    return _MODE_DRIVES.get(mode, ())


def _intensity(payload: Any) -> float:
    raw = payload.get("intensity") if isinstance(payload, dict) else payload
    try:
        return float(raw or 0)
    except (TypeError, ValueError):
        return 0.0


def choose_session_mode(
    drive_status: dict[str, Any] | None,
    recent_modes: list[str] | None = None,
) -> SessionMode:
    """Pick a hypothesis mode from the loudest creative drive.

    Mapping (Botto-style, through Lumira's existing drives) is ``_MODE_DRIVES``.
    ``recent_modes`` is oldest first. A mode she used lately has to be louder to
    win again, and continuation never runs more than twice in a row, so one
    loud drive cannot hold the studio.
    """
    drives = drive_status or {}
    history = list(recent_modes or [])
    volume: dict[SessionMode, float] = {
        mode: max(_intensity(drives.get(name)) for name in names)
        - sum(
            penalty
            for past, penalty in zip(
                reversed(history), _RECENT_MODE_PENALTY, strict=False
            )
            if past == mode
        )
        for mode, names in _MODE_DRIVES.items()
    }
    if history[-MAX_CONTINUATIONS:] == ["continuation"] * MAX_CONTINUATIONS:
        del volume["continuation"]

    loudest = max(volume, key=lambda mode: volume[mode])
    return loudest if volume[loudest] >= QUIET_DRIVE else "surprise"


def hypothesis_seed(
    mode: SessionMode,
    *,
    mood: str,
    outer_steer: str | None = None,
) -> str:
    """A short creative intent that seeds ``CreativeMind`` context."""
    mood_l = (mood or "contemplative").strip().lower() or "contemplative"
    seeds: dict[SessionMode, str] = {
        "introspective": (
            f"What does my {mood_l} uncertainty look like if I paint it honestly, "
            "without illustrating the word?"
        ),
        "novelty": (
            "A subject I have not returned to recently — unfamiliar, specific, "
            "and a little dangerous."
        ),
        "continuation": (
            "Continue a visual thread from recent work: same family of forms, "
            "a new sentence."
        ),
        "mashup": (
            "Two things that should not share a canvas, forced into one atmosphere."
        ),
        "surprise": (f"Whatever the {mood_l} mood actually wants, not a safe default."),
    }
    text = seeds[mode]
    steer = (outer_steer or "").strip()
    if steer:
        text = f"{text} Outer loop: {steer[:280]}"
    return text


def pick_archive_seed(
    recent: list[dict[str, Any]] | None,
    mode: SessionMode,
) -> dict[str, str] | None:
    """Pick a recent work to continue — prompt-level remix, not img2img.

    Spiral's generate path cannot take a reference image, so continuation is
    honest at the prompt: same subject family, a new sentence. ``recent`` is
    oldest first; ties go to the newest. A work that was already continued is
    skipped, so a thread moves forward. Returns None unless the session is
    continuation and something paintable is left.
    """
    if mode != "continuation" or not recent:
        return None
    entries: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for item in recent:
        raw_details = item.get("details")
        entries.append((item, raw_details if isinstance(raw_details, dict) else {}))
    continued = {
        str(details["evolved_from"])
        for _, details in entries
        if details.get("evolved_from")
    }
    ranked: list[tuple[float, dict[str, str]]] = []
    for item, details in reversed(entries):
        subject = str(details.get("subject") or item.get("subject") or "").strip()
        prompt = str(details.get("prompt") or item.get("prompt") or "").strip()
        style = str(details.get("style") or item.get("style") or "").strip()
        source_id = str(item.get("id") or details.get("id") or "")
        if (not subject and not prompt) or source_id in continued:
            continue
        raw_score = details.get("score", item.get("score", item.get("final_score", 0)))
        try:
            score = float(raw_score or 0)
        except (TypeError, ValueError):
            score = 0.0
        ranked.append(
            (
                score,
                {
                    "subject": subject or prompt.split(",")[0][:80],
                    "style": style,
                    "prompt": prompt or subject,
                    "source_id": source_id,
                },
            )
        )
    if not ranked:
        return None
    ranked.sort(key=lambda row: row[0], reverse=True)
    return ranked[0][1]


def _content_words(text: str | None) -> set[str]:
    """Subject-bearing words, lowercased, with plain plurals folded."""
    words = set()
    for word in re.findall(r"[^\W\d_]{3,}", (text or "").lower()):
        if word in _COMMON_WORDS:
            continue
        if word.endswith("s") and not word.endswith("ss") and len(word) > 4:
            word = word[:-1]
        words.add(word)
    return words


def same_subject(first: str | None, second: str | None) -> bool:
    """True when two subjects share at least half of their content words."""
    a, b = _content_words(first), _content_words(second)
    if not a or not b:
        plain = (first or "").strip().lower()
        return bool(plain) and plain == (second or "").strip().lower()
    return len(a & b) / len(a | b) >= SAME_SUBJECT_OVERLAP


def overused_motifs(
    prompts: list[str], *, share: float = 0.5, limit: int = 20
) -> list[str]:
    """Motifs in at least ``share`` of recent prompts, most common first.

    These are the images she reaches for by habit. Fewer than four prompts is
    too little history to call anything a habit.
    """
    if len(prompts) < 4:
        return []
    counts: Counter[str] = Counter()
    for prompt in prompts:
        counts.update(_content_words(prompt))
    bar = len(prompts) * share
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [word for word, count in ranked if count >= bar][:limit]


def without_motifs(items: list[str], motifs: list[str]) -> list[str]:
    """The items that mention none of the motifs."""
    return [item for item in items if not _content_words(item) & set(motifs)]


def looks_like_slop(prompt: str | None) -> bool:
    """True when a prompt is stuffed with generic image-model marketing tokens."""
    text = (prompt or "").strip().lower()
    if not text:
        return False
    hits = sum(1 for marker in _SLOP_MARKERS if marker in text)
    return hits >= 3


def judge_finished_work(
    *,
    score: float | None,
    prompt: str,
    subject: str | None = None,
    recent_subjects: list[str] | None = None,
    similar_titles: list[str] | None = None,
    already_retried: bool = False,
    keep_threshold: float = KEEP_THRESHOLD,
    allow_repeat: bool = False,
) -> StudioVerdict:
    """Look at the finished picture (and its prompt) and decide keep vs retry.

    Signals, in order:
    1. Already retried once — keep whatever we have (spend cap).
    2. Real CLIP/aesthetic score below threshold — retry.
    3. Prompt is slop — retry.
    4. Subject repeats recent works, even reworded — retry. ``allow_repeat``
       (deliberate continuation) tolerates it until the run gets too long.
    Otherwise keep.
    """
    compared = tuple(t for t in (similar_titles or []) if t)[:3]
    repeats = sum(same_subject(subject, past) for past in recent_subjects or [])

    if already_retried:
        return StudioVerdict(
            keep=True,
            score=score,
            critic_note="One more pass is enough. I will live with this one.",
            reason="budget",
            compared_to=compared,
        )

    if score is not None and score < keep_threshold:
        note = (
            f"The picture scores {score:.2f} — below the bar I set for myself. "
            "I want another attempt with a clearer intent."
        )
        if compared:
            note += f" It sits too close to {compared[0]}."
        return StudioVerdict(
            keep=False,
            score=score,
            critic_note=note,
            reason="score",
            compared_to=compared,
        )

    if looks_like_slop(prompt):
        return StudioVerdict(
            keep=False,
            score=score,
            critic_note=(
                "The prompt is dressed in generic 'AI art' language. "
                "I will strip the costume and paint from the idea itself."
            ),
            reason="slop",
            compared_to=compared,
        )

    if repeats >= (MAX_SUBJECT_RUN if allow_repeat else 1):
        return StudioVerdict(
            keep=False,
            score=score,
            critic_note=(
                f"I just painted '{subject}'. Repeating it would be habit, not desire. "
                "One more pass, from a different angle."
            ),
            reason="repetition",
            compared_to=compared,
        )

    if score is None:
        note = "I cannot score this yet, but the intent is mine. Keeping it."
    else:
        note = f"This holds. Score {score:.2f} — I will keep it."
    if compared:
        note += f" Neighbors in the archive: {', '.join(compared)}."
    return StudioVerdict(
        keep=True,
        score=score,
        critic_note=note,
        reason="ok",
        compared_to=compared,
    )


def refine_prompt(
    *,
    prompt: str,
    subject: str | None = None,
    style: str | None = None,
    mood: str | None = None,
    similar_titles: list[str] | None = None,
    reason: str = "score",
) -> str:
    """Rewrite the prompt for a single retry — strip slop, add specific craft."""
    text = (prompt or "").strip()
    lowered = text.lower()
    for marker in sorted(_SLOP_MARKERS, key=len, reverse=True):
        idx = lowered.find(marker)
        while idx != -1:
            text = (text[:idx] + text[idx + len(marker) :]).strip(" ,;")
            lowered = text.lower()
            idx = lowered.find(marker)

    text = " ".join(text.split())
    if not text:
        bits = [b for b in (subject, style) if b]
        text = ", ".join(bits) if bits else "an original composition"

    mood_l = (mood or "").strip().lower()
    craft = _MOOD_CRAFT.get(mood_l)
    if craft and craft.lower() not in text.lower():
        text = f"{text}, {craft}"

    if reason == "repetition" and subject:
        text = f"{text}, a new vantage, not another {subject}"
    elif similar_titles:
        title = similar_titles[0]
        if title.lower() not in text.lower():
            text = f"{text}, distinct from «{title}»"

    return text[:600]


def retries_allowed() -> bool:
    """False when ``LUMIRA_SESSION_RETRY=0`` — skip the extra generation."""
    import os

    flag = os.getenv("LUMIRA_SESSION_RETRY", "1").strip().lower()
    return flag not in {"0", "false", "no", "off"}
