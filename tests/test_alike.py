"""Points that say the same in other words (JOB-151). All of them are made up."""

from __future__ import annotations

from typing import Any

import pytest

from jobops.alike import Pair, choose, digest, pairs

DEFECT = "Fixed a release defect that reported failed Helm releases as successful."
#: The same work, with other words and one more sentence
DEFECT_OLD = (
    "Repaired a CI defect that reported failed Helm releases as successful. Added explicit "
    "checks to every step so that a failed rollout stops the pipeline for all teams."
)
BUDGET = "Own cost reports and the yearly budget for 3 cloud accounts; built the 2027 plan."
BUDGET_OLD = (
    "Own cloud cost reporting and planning for 3 accounts. Built the 2027 budget from the costs "
    "of the last year, and presented it."
)
TUNED = "Tuned requests, autoscaling and disruption budgets for 5 services."
TUNED_OLD = (
    "Improved the resilience of 5 services by tuning resource requests, limits, autoscaling and "
    "disruption budgets. Led recovery drills."
)
OTHER = [
    "Moved a portal for customers to the shared platform without a change to its addresses.",
    "Led an upgrade of 5 production clusters at night with no change in the error rate.",
    "Built an assistant that sorts failed pipelines and suggests fixes in the chat.",
    "Ran 40 production releases in 12 months.",
]


def draft(*points: str, **more: Any) -> dict[str, Any]:
    job = {"title": "Engineer", "company": "Example Corp", "points": list(points)}
    return {"jobs": [job], "projects": []} | more


@pytest.mark.parametrize(
    ("new", "old"), [(DEFECT, DEFECT_OLD), (BUDGET, BUDGET_OLD), (TUNED, TUNED_OLD)]
)
def test_other_words_and_more_sentences_are_seen(new: str, old: str) -> None:
    where = "Engineer, Example Corp"
    assert pairs(draft(new, *OTHER, old)) == [Pair(where, new, old)]


def test_other_work_is_not_alike() -> None:
    assert pairs(draft(*OTHER, DEFECT, BUDGET, TUNED)) == []
    # Two jobs can have done the same work
    two = draft(DEFECT)["jobs"] + draft(DEFECT_OLD)["jobs"]
    assert pairs({"jobs": two, "projects": []}) == []
    # A few words in common say little
    assert pairs(draft("Wrote runbooks in Python.", "Wrote tests in Python.")) == []


def test_the_person_chooses() -> None:
    [pair] = pairs(draft(DEFECT, DEFECT_OLD))
    for choice, left in (
        (pair.keep_first, [DEFECT]),
        (pair.keep_second, [DEFECT_OLD]),
        (f"both-{pair.key}", [DEFECT, DEFECT_OLD]),
    ):
        d = draft(DEFECT, DEFECT_OLD)
        choose(d, [choice], [])
        assert d["jobs"][0]["points"] == left
        assert pairs(d) == []  # and it is not asked again
    assert "both" not in draft(DEFECT)

    d = draft(DEFECT, DEFECT_OLD)
    choose(d, [], [])  # no choice changes nothing
    assert len(d["jobs"][0]["points"]) == 2 and pairs(d) == [pair]
    choose(d, [], [pair.key])  # an earlier answer still counts
    assert pairs(d) == []


def test_no_choice_removes_both() -> None:
    [pair] = pairs(draft(DEFECT, DEFECT_OLD))
    d = draft(DEFECT, DEFECT_OLD)
    choose(d, [pair.keep_first, pair.keep_second], [])
    assert d["jobs"][0]["points"] == [DEFECT]
    # The point to keep was rewritten on the page, so the other one stays
    d = draft("Something else.", DEFECT_OLD)
    choose(d, [pair.keep_first], [])
    assert d["jobs"][0]["points"] == ["Something else.", DEFECT_OLD]
    same = digest(DEFECT)
    choose(d := draft(DEFECT), [f"{same}-{same}", "junk", "both-junk", ""], ["gone-gone"])
    assert d == draft(DEFECT)
