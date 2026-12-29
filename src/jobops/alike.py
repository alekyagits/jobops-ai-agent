"""Points of one job that may say the same thing in other words (JOB-151).

A new resume often rewords what the profile has. Comparing letters does not see that, and one
more sentence hides it. So this compares the words that matter, tools and numbers, and counts
them against the shorter of the two points.

Two points that look alike can still be about different work. Nothing is removed here: the check
page shows the two, and the person keeps the one, the other or both.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

#: The part of the shorter point that the other one says too. Points about other work come to
#: less than half, reworded ones to six tenths and more.
ENOUGH = 0.55
#: With fewer words in common, very short points would look alike
WORDS = 4
_NUMBER = 1.5  # says more than a word
_SMALL = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "by",
        "for",
        "from",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "then",
        "this",
        "to",
        "was",
        "were",
        "with",
        "while",
        "which",
        "who",
        "per",
        "no",
        "not",
        "so",
        "each",
        "other",
        "own",
        "only",
        "before",
        "after",
        "than",
        "also",
        "using",
        "use",
        "used",
        "one",
    ]
)
#: What the form sends for a pair: the point to keep and the one to drop, or "both"
_CHOICE = re.compile(r"(?P<keep>[0-9a-f]{12})-(?P<drop>[0-9a-f]{12})")
_BOTH = re.compile(r"both-([0-9a-f]{12}-[0-9a-f]{12})")


@dataclass(frozen=True)
class Pair:
    where: str  # the job or project
    first: str
    second: str

    @property
    def key(self) -> str:
        return pair_key(self.first, self.second)

    @property
    def keep_first(self) -> str:
        return f"{digest(self.first)}-{digest(self.second)}"

    @property
    def keep_second(self) -> str:
        return f"{digest(self.second)}-{digest(self.first)}"


def digest(point: str) -> str:
    return hashlib.sha256(" ".join(point.casefold().split()).encode()).hexdigest()[:12]


def pair_key(first: str, second: str) -> str:
    return "-".join(sorted((digest(first), digest(second))))


def numbers(point: str) -> list[str]:
    return sorted(x.replace(",", "") for x in re.findall(r"\d[\d.,]*\d|\d", point))


def _words(point: str) -> dict[str, float]:
    """The words that matter and their weight. The start of a longer word is enough, so that
    ``deploys`` and ``deployments`` are one."""
    found: dict[str, float] = {}
    for word in re.findall(r"\d[\d.,]*\d|\d|[^\W\d_]+", point.casefold()):
        if word[0].isdigit():
            found[word.replace(",", "")] = _NUMBER
        elif len(word) > 1 and word not in _SMALL:
            found[word[:5] if len(word) > 5 else word.rstrip("s")] = 1.0
    return found


def _alike(a: dict[str, float], b: dict[str, float]) -> bool:
    both = a.keys() & b.keys()
    if len(both) < WORDS:
        return False
    return sum(a[w] for w in both) >= ENOUGH * min(sum(a.values()), sum(b.values()))


def _rows(draft: dict[str, Any]) -> Iterable[tuple[str, list[str]]]:
    for job in draft["jobs"]:
        yield ", ".join(x for x in (job["title"], job["company"]) if x), job["points"]
    for project in draft["projects"]:
        yield project["name"], project["points"]


def pairs(draft: dict[str, Any]) -> list[Pair]:
    """The points of the same job or project that look alike, without those the person wanted
    to keep both."""
    answered = set(draft.get("both", []))
    found: list[Pair] = []
    for where, points in _rows(draft):
        words = [_words(p) for p in points]
        found += [
            Pair(where, points[i], points[j])
            for i in range(len(points))
            for j in range(i + 1, len(points))
            if _alike(words[i], words[j]) and pair_key(points[i], points[j]) not in answered
        ]
    return found


def choose(draft: dict[str, Any], choices: Sequence[str], answered: Iterable[str]) -> None:
    """Do what the person picked. ``answered`` are the pairs they kept both of before. A point
    goes only while the one that they keep for it is there, so no choice removes both."""
    both = set(answered)
    for choice in choices:
        if kept := _BOTH.fullmatch(choice):
            both.add(kept[1])
        elif picked := _CHOICE.fullmatch(choice):
            for _, points in _rows(draft):
                there = {digest(p) for p in points}
                if picked["keep"] in there and picked["keep"] != picked["drop"]:
                    points[:] = [p for p in points if digest(p) != picked["drop"]]
    # Only for points that are still there, so the list cannot grow without end
    there = {digest(p) for _, points in _rows(draft) for p in points}
    if both := {key for key in both if set(key.split("-")) <= there}:
        draft["both"] = sorted(both)
