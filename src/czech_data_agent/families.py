"""Detect Dataset Families: groups of near-identical Datasets the Publisher did not declare as a series.

Example: Kraj Vysočina publishes "ZPS obec Humpolec", "ZPS obec Rožná", ... (2 680 of them), each
with the same description apart from the municipality name. See ADR 0003.

A family is found when Datasets of one Publisher share a *title template* (the title with numbers
masked and one run of up to MAX_VARYING_WORDS words masked, anywhere in the title) **and** the same
description once those words and numbers are masked. The varying run may sit at the end ("ZPS obec
Humpolec") or in the middle ("výsledky za okres Žďár nad Sázavou a jeho obce"). The description
check keeps genuinely different Datasets apart even when their titles look alike (e.g. the many
"Sčítání 2021 - ..." tables).
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Iterable

from pydantic import BaseModel

from .models import Dataset

MIN_FAMILY_SIZE = 5
MAX_VARYING_WORDS = 5  # "Nové Město na Moravě", "Bystřice nad Pernštejnem"

_NUMBER = re.compile(r"\d+")
_STAR_RUN = re.compile(r"∗(?:[\s,.\-–]*∗)*")


class Family(BaseModel):
    id: str
    title: str
    members: list[str]
    variants: list[str]


Span = tuple[int, int]  # (start, length) of the varying words in the title; (0, 0) = none


def _mask_numbers(text: str) -> str:
    return _NUMBER.sub("#", text.casefold()).strip()


def _says_more(d: Dataset) -> bool:
    title, description = _mask_numbers(d.title), _mask_numbers(d.description)
    return (
        bool(description)
        and description not in title
        and title not in description[: len(title) + 5]
    )


def _spans(n_words: int) -> Iterable[Span]:
    yield 0, 0
    for length in range(1, min(MAX_VARYING_WORDS, n_words - 1) + 1):
        for start in range(1, n_words - length + 1):  # never the first word: it names the thing
            yield start, length


def _family_key(d: Dataset, span: Span) -> tuple[str, str, str]:
    words = _mask_numbers(d.title).split()
    start, length = span
    varying = words[start : start + length]
    template = " ".join([*words[:start], *(["∗"] if length else []), *words[start + length :]])
    description = _mask_numbers(d.description)
    for word in varying:
        description = re.sub(rf"(?<!\w){re.escape(word)}(?!\w)", "∗", description)
    description = _STAR_RUN.sub("∗", description)
    publisher = d.publisher.iri if d.publisher else ""
    return publisher, template, description


def _variant(d: Dataset, span: Span) -> str:
    words = d.title.split()
    start, length = span
    varying = " ".join(words[start : start + length])
    rest = " ".join([*words[:start], *words[start + length :]])
    numbers = " ".join(_NUMBER.findall(rest))
    return " ".join(p for p in (varying, numbers) if p) or d.title


def _title(d: Dataset, span: Span) -> str:
    words = d.title.split()
    start, length = span
    title = " ".join([*words[:start], *(["…"] if length else []), *words[start + length :]])
    title = _NUMBER.sub("…", title)
    return re.sub(r"…(?:[\s\-–.]*…)+", "…", title).strip()


def detect_families(datasets: Iterable[Dataset]) -> list[Family]:
    """Group standalone Datasets into families. Datasets in no family are simply not returned."""
    candidates: dict[tuple, list[tuple[Dataset, Span]]] = defaultdict(list)
    for d in datasets:
        # When the description only repeats the title it cannot vouch that two titles differ
        # merely by a place: then only numbers (years, dates) may vary.
        spans = _spans(len(d.title.split())) if _says_more(d) else [(0, 0)]
        for span in spans:
            candidates[_family_key(d, span)].append((d, span))

    # Largest groups first, so "ZPS obec Dolní …" does not split off from "ZPS obec …".
    assigned: set[str] = set()
    # Groups whose title template matches merge into one family: the ZPS data, for example, comes
    # as four layers per municipality, all titled "ZPS obec <name>" but described differently.
    merged: dict[tuple[str, str], list[tuple[Dataset, Span]]] = defaultdict(list)
    for (publisher, _, _), group in sorted(candidates.items(), key=lambda kv: -len(kv[1])):
        free = [(d, span) for d, span in group if d.iri not in assigned]
        if len(free) < MIN_FAMILY_SIZE:
            continue
        assigned.update(d.iri for d, _ in free)
        merged[(publisher, _title(*free[0]))].extend(free)

    return [
        Family(
            id="family:" + hashlib.sha1("\x1f".join(key).encode()).hexdigest()[:16],
            title=key[1],
            members=[d.iri for d, _ in group],
            variants=sorted({_variant(d, span) for d, span in group}),
        )
        for key, group in merged.items()
    ]
