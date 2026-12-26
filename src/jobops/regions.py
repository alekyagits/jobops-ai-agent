"""The countries JobOps can search (JOB-107).

``JOBOPS_REGIONS`` says which of them this installation uses; the default is India alone. A
region brings its own place names, so that no other module has to know a country by name.
A profile is scored by the regions of its places (JOB-109) and company boards can belong to one
(JOB-111). A list shows the jobs of one region: the person's own first, and with the buttons in the
header any other that is on (JOB-130). Nothing is shown of
one that is switched off; its postings stay stored until someone purges them (JOB-114).
Resumes follow the
job's region (``jobops.resume_style``, JOB-112).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class Region:
    name: str  # as in JOBOPS_REGIONS
    country: str  # as the location parser writes it: "Austin, TX, United States"
    #: Location labels whose postings are stored when JOBOPS_TARGET_LOCATIONS is not set.
    places: tuple[str, ...]
    label: str  # on its button

    @property
    def remote(self) -> str:
        return f"Remote, {self.country}"


#: In the order they are shown.
REGIONS: dict[str, Region] = {
    region.name: region
    for region in (
        Region(
            "india",
            "India",
            places=("Bengaluru, India", "Hyderabad, India", "Remote, India"),
            label="India",
        ),
        # Cities come from the person: there are too many good ones to guess.
        Region(
            "us", "United States", places=("United States", "Remote, United States"), label="USA"
        ),
    )
}


def pick_regions(names: Iterable[str]) -> tuple[Region, ...]:
    """The named regions, each once and in the order above. An unknown name is an error."""
    wanted = {name.strip().lower() for name in names}
    unknown = sorted(wanted - REGIONS.keys())
    if unknown:
        raise ValueError(f"unknown region {', '.join(map(repr, unknown))}; known: {known()}")
    if not wanted:
        raise ValueError(f"no region is switched on; known: {known()}")
    return tuple(region for name, region in REGIONS.items() if name in wanted)


def regions_of(labels: Iterable[str]) -> tuple[Region, ...]:
    """The regions a posting's locations are in, each once."""
    ends = [label.rpartition(", ")[2] for label in labels]
    return tuple(region for region in REGIONS.values() if region.country in ends)


def region_label(labels: Iterable[str]) -> str:
    """One word for the metrics, so that every posting counts once: a region's name,
    ``several``, or ``other`` for none that JobOps knows."""
    found = regions_of(labels)
    return "other" if not found else found[0].name if len(found) == 1 else "several"


def known() -> str:
    return ", ".join(REGIONS)
