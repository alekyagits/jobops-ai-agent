"""What does a company's email mean for the application? (JOB-119)

``classify`` sorts an email into one kind by written rules: no model reads it, and nothing in
it is followed. ``suggest`` turns the kind into the stage to offer the person, who decides.

The rules read one sentence at a time and look for wordings that say one thing:

* A sentence about what may happen ("if your profile fits, we will schedule an interview"), or
  a warning about fraud ("we never ask for money before a job offer"), counts for nothing.
* An invitation or offer in a sentence that says no ("we will not schedule an interview")
  counts for nothing either.
* Thanks for applying opens nearly every email, rejections too, so it decides only when
  nothing else is said.
* An acknowledgement often tells how hiring goes ("the first step is a call with a recruiter").
  It is an invitation only when it asks the person themselves to pick a time or take a test.
* A rejection next to an invitation or an offer is ``unclear``. So is an email that sounds like
  bad news ("unfortunately") without a known rejection, and one in which nothing was found, such
  as one in another language. Calling a rejection good news is the
  worst mistake here, and ``unclear`` costs the person one look at the email.
"""

from __future__ import annotations

import re
from typing import Literal

from jobops.tracker import MOVES, STEPS, Stage

type Kind = Literal["received", "interview", "assessment", "rejection", "offer", "unclear"]

#: The stage each kind leads to. The others change nothing.
LEADS_TO: dict[Kind, Stage] = {
    "interview": "interviewing",
    "assessment": "interviewing",
    "rejection": "rejected",
    "offer": "offer",
}
#: What a company has to say stands at the top; below are signatures and older emails.
READ_CHARS = 6000


def _any(*patterns: str) -> re.Pattern[str]:
    return re.compile("|".join(f"(?:{p})" for p in patterns))


_TALK = r"(?:interview|call|chat|conversation|discussion|meeting|screen(?:ing)?|round)"
_ROLE = r"(?:role|position|job|opening|opportunity|vacancy|requisition)"
_TASK = (
    r"(?:assessments?|assignments?|coding (?:test|challenge|exercise|round)s?|take[- ]home"
    r"|(?:online|technical|skills?|aptitude|programming|hackerrank|codility) (?:test|challenge)s?"
    r"|case study|(?:small|short|practical) (?:exercise|task))"
)
#: "Offer you the role", but not "offer you feedback" or "offer you an interview".
_OFFER_YOU = (
    r"offer you\b(?! (?:an? |the |some )?(?:\w+ )?"
    r"(?:interview|slot|feedback|chance|opportunity|call|time|discount|free)\b)"
)
_SIGNS: dict[Kind, re.Pattern[str]] = {
    "rejection": _any(
        r"(?:not|n't|unable to|cannot) (?:to )?(?:be |been )?"
        r"(?:mov|proceed|progress|tak|advanc|continu)\w*\b.{0,40}"
        r"\b(?:forward|ahead|further|with your|your (?:application|candidacy)|you\b)",
        r"(?:not|n't) (?:be )?(?:mov(?:e|ing) forward|proceed(?:ing)?)\b",
        r"(?:other|another|different) (?:candidate|applicant)s?\b",
        r"\bcandidates? whose\b",
        r"\bsomeone else\b",
        r"\b(?:pursu|proceed|mov|go)\w*\b.{0,30}\b(?:candidate|applicant)s? (?:with|who)\b",
        r"\b(?:do|does|did)(?: not|n't) (?:\w+ ){0,2}(?:meet|match|fit|align)\b",
        r"\bno longer (?:hiring|recruiting|accepting|available|open|looking)\b",
        r"\bclosed (?:all|the|this|your) (?:\w+ ){0,3}(?:application|role|position|opening)s?\b",
        r"(?:not|n't) (?:been )?(?:selected|shortlisted|successful|chosen)\b",
        r"\bunsuccessful\b",
        r"(?:not|n't) (?:to )?(?:select|shortlist|pursue)\b",
        rf"\b{_ROLE}\b.{{0,40}}\b(?:has|have|is|was|been)\b.{{0,20}}"
        r"\b(?:filled|closed|cancell?ed|put on hold|on hold)\b",
        r"(?:\bunable|\bnot|\bcannot|n't)\b.{0,30}"
        r"\b(?:offer you|invite you|(?:extend|make)\b.{0,20}\boffer)\b",
        r"\b(?:hired|hiring|chose|chosen|selected|appointed) an?(?:other)? "
        r"(?:\w+ )?(?:candidate|applicant)\b",
        r"\b(?:going|gone|go|went) with\b.{0,20}\b(?:candidate|applicant)s?\b",
        rf"\bfilled (?:this|the|that) (?:\w+ )?{_ROLE}\b",
        r"\bapplication (?:is|has been|was) (?:\w+ )?(?:closed|declined|rejected)\b",
        r"\bdecided against\b",
        r"\b(?:it's|it is) a no\b",
        r"\b(?:do|does|did)(?: not|n't) (?:pass|clear|qualify)\b",
        r"\bscore (?:is|was) (?:\w+ )?below\b",
        r"\b(?:no longer|not) (?:being )?(?:consider|under consideration|in consideration)\w*",
        r"\bnot (?:the right|a (?:good |strong |close )?)(?:fit|match)\b",
        r"\bregret to inform\b",
        r"\bdecided to (?:close|pass|go (?:in a different|another))",
        r"\bwish you (?:every success|(?:all )?the (?:very )?best|(?:good )?luck|success)\b"
        r".{0,40}\b(?:search|career|endeavou?rs|future)\b",
    ),
    "offer": _any(
        r"\b(?:pleased|delighted|happy|excited|thrilled|glad|pleasure) to (?:formally )?"
        rf"(?:{_OFFER_YOU}|make you an offer\b)",
        r"\b(?:accept|sign|review)\b.{0,20}\b(?:the|your|this|our) (?:\w+ )?offer\b",
        r"\bextend(?:ing)? (?:you )?an? (?:\w+ ){0,2}offer\b",
        r"\b(?:your|the attached|attached is (?:your|the)|sign the) (?:\w+ )?offer letter\b",
        rf"\b(?:would|'d) (?:like|love) to {_OFFER_YOU}",
        r"\byour (?:job |employment )?offer (?:from|for|is|with|details)\b",
        r"\boffer of employment\b",
        r"\bletter of intent\b",
        r"\b(?:your|confirm the) (?:joining|start) date\b",
        r"\bwe want you on (?:the|our) team\b",
    ),
    "assessment": _any(
        r"\b(?:your|the) test (?:link|is|will)\b",
        r"\b(?:send|submit|share|upload)\b.{0,20}\byour (?:solution|submission|code)\b",
        rf"\b(?:complete|take|do|finish|submit|attempt|start|begin|solve)\b.{{0,60}}\b{_TASK}\b",
        rf"\b(?:invit\w+|assigned|sent you|sending you|share[ds]?|sharing)\b.{{0,60}}\b{_TASK}\b",
        rf"\b{_TASK}\b.{{0,60}}\b(?:link|deadline|expires?|within|hours|due|below|invitation)\b",
        rf"\bnext (?:step|stage|round) is\b.{{0,30}}\b{_TASK}\b",
        r"\b(?:finish|complete|start|solve|take) (?:the|your|this|our) (?:\w+ )?challenge\b",
        r"\b(?:return|send|submit)\b.{0,10}\byour answers\b",
    ),
    "interview": _any(
        rf"\b(?:schedul|arrang|organi[sz]|set(?:ting)? up|book|confirm|reschedul)\w*\b"
        rf".{{0,60}}\b{_TALK}\b",
        rf"\binvit\w+\b.{{0,60}}\b{_TALK}\b",
        rf"\b{_TALK}\b.{{0,40}}\b(?:invitation|confirmed|scheduled|confirmation)\b",
        r"\b(?:would like|'d like|'d love|would love|want|keen) to "
        r"(?:interview|speak|talk|meet|chat|connect|have a)\b",
        r"\b(?:share|send|let us know|provide|confirm|what is|what's)\b.{0,40}"
        r"\b(?:availability|available (?:times?|slots?))\b",
        r"\b(?:pick|choose|select|book) an? (?:time|slot|convenient)\b",
        r"\b(?:move|moving|moved|advance|proceed)\w*\b.{0,40}\b(?:next|first|second|final) "
        r"(?:round|stage|interview)\b",
        r"\bare you (?:free|available)\b",
        r"\binterview (?:details|schedule|slot|link|date|time)\b",
        rf"\bnext (?:up|step|stage|round) is\b.{{0,30}}\b{_TALK}\b",
        r"\byour (?:resume|cv|profile|application) (?:has been|is|was) shortlisted\b",
        r"\bwalk-?in (?:drive|interview)\b",
        r"\bwhen can we (?:speak|talk|meet|chat)\b",
        r"\bmade it to (?:the )?(?:\w+ )?round\b",
        r"\bdo you have (?:\d+|a few|some|half)\b.{0,30}\b(?:talk|chat|speak|call|connect|meet)\b",
        r"\b(?:times?|slots?|dates?)\b.{0,20}\b(?:works?|suits?)\b",
        r"\b(?:like|love|want) you to (?:meet|speak|talk|interview)\b",
        r"\blook(?:ing)? forward to (?:speaking|talking|meeting|interviewing|our)\b",
        rf"\b(?:proceed|continue|go ahead) with\b.{{0,30}}\b{_TALK}\b",
    ),
    "received": _any(
        r"\bthank(?:s| you)\b.{0,60}\b(?:apply|applying|applied|application|interest|submitting)\b",
        r"\breceived your (?:\w+ )?(?:application|resume|cv)\b",
        r"\b(?:application|resume|cv)\b.{0,40}"
        r"\b(?:received|submitted|reached us|under review|in review)\b",
        r"\bthank(?:s| you) for (?:considering|choosing)\b",
        r"\b(?:going through|reviewing) (?:the |all )?applications\b",
        r"\byour (?:details|application) (?:is|are) (?:now )?with\b",
        r"\b(?:review|reviewing) your (?:application|profile|resume|cv)\b",
    ),
}
#: Speaks of what may happen, to whom it may, or in general.
_MAYBE = _any(
    r"\b(?:if|whether|should|unless|once|when) (?:we|our|your|there|the|it|selected|shortlisted"
    r"|successful|a match|you(?:'re| are) (?:not )?(?:selected|shortlisted|successful|a\b))",
    r"\b(?:selected|shortlisted|qualified|successful|suitable) (?:candidate|applicant|profile)s?\b",
    r"\bonly (?:those|candidates|applicants)\b",
    r"\bwe(?:'ll| will)\b.{0,60}\b(?:contact|reach out|in touch|get back|let you know)\b",
    r"\b(?:may|might) (?:be|contact|reach|invite|ask|schedule)\b",
    r"\b(?:our|the) (?:hiring|interview|recruit\w+|selection) process\b",
    r"\b(?:typically|usually|generally|normally)\b",
    r"\binterview (?:guide|tips|process|preparation|resources?)\b",
)
#: An email that says the application arrived.
_ARRIVED = _any(
    r"\bthank(?:s| you)\b.{0,20}\bfor (?:applying|your (?:job )?application|submitting)\b",
    r"\b(?:received|got) your (?:\w+ )?(?:application|resume|cv)\b",
    r"\bapplication (?:\w+ ){0,3}(?:received|submitted)\b",
)
#: Asks this person, now.
_TO_YOU = _any(
    r"\b(?:we|i)(?:'d| would) (?:like|love) (?:to|you to) (?:invite|schedule|arrange|set up|book"
    r"|interview|speak|talk|meet|chat|connect|have|take|complete|move|proceed)\b",
    r"\b(?:invite you|inviting you|you(?:'ve| have| are|'re)(?: been)? invited)\b",
    r"\b(?:pick|choose|select|book) an? (?:time|slot|convenient)\b",
    r"\byour availability\b|\btimes? that (?:suits?|works?)\b|\bare you (?:free|available)\b",
    r"\byour interview (?:is|has been|on|with)\b|\bschedule your\b",
    r"\b(?:you are|you're|you have been|you've been) (?:mov|shortlist|select)\w*",
    rf"\b(?:complete|take|finish|start|submit)\b.{{0,40}}\b{_TASK}\b",
)
_FRAUD = _any(r"\bfraud", r"\bscam", r"\bbeware\b", r"\bnever (?:ask|request|charge)", r"\bfake\b")
_SAYS_NO = _any(
    r"\bnot\b", r"n't\b", r"\bunable\b", r"\bcannot\b", r"\bunfortunately\b", r"\bno longer\b"
)
#: Bad news without a wording known above: enough to doubt anything good in the same email.
_BAD_TONE = _any(r"\bunfortunately\b", r"\bsadly\b", r"\bregret\b", r"\bdecided not\b")
#: Kinds that a "no" in the same sentence takes back. The first one found is the answer: an
#: offer often comes with a call to talk about it, and a test is done before the interview.
_GOOD_NEWS: tuple[Kind, ...] = ("offer", "assessment", "interview")

_QUOTED = re.compile(r"^\s*>.*$", re.M)
_OLDER = re.compile(r"^\s*on .{5,200}? wrote:\s*$", re.I | re.M | re.S)
#: Job systems send back what the person wrote; none of that is the company speaking.
_OWN_WORDS = re.compile(
    r"\bcopy of (?:your|the) (?:\w+ )?(?:application|answers|responses|submission)\b", re.I
)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n\s*\n|\n(?=\s*(?:[-*\u2022]|\d+[.)])\s)")


def classify(subject: str, text: str) -> Kind:
    sentences = [s for s in _sentences(subject, text) if not _MAYBE.search(s)]
    found = _signs(sentences)
    good: list[Kind] = [kind for kind in _GOOD_NEWS if kind in found]
    if "rejection" in found:
        return "unclear" if good else "rejection"
    if any(_BAD_TONE.search(s) for s in sentences):
        return "unclear"
    if good and any(_ARRIVED.search(s) for s in sentences) and "offer" not in good:
        good = good if any(_TO_YOU.search(s) for s in sentences) else []
    if good:
        return good[0]
    return "received" if "received" in found else "unclear"


def _signs(sentences: list[str]) -> set[Kind]:
    found: set[Kind] = set()
    for sentence in sentences:
        if _FRAUD.search(sentence):
            continue
        says_no = _SAYS_NO.search(sentence) is not None
        for kind, pattern in _SIGNS.items():
            if not (says_no and kind in _GOOD_NEWS) and pattern.search(sentence):
                found.add(kind)
    return found


def _sentences(subject: str, text: str) -> list[str]:
    older = _OLDER.search(text)
    body = _QUOTED.sub("", text[: older.start()] if older else text)[:READ_CHARS]
    own = _OWN_WORDS.search(body)
    body = body[: own.start()] if own else body
    plain = body.lower().replace("\u2019", "'").replace("\u2018", "'")
    subject = subject.lower().replace("\u2019", "'")
    return [" ".join(s.split()) for s in (subject, *_SENTENCE.split(plain)) if s.strip()]


def suggest(kind: Kind, stage: Stage) -> Stage | None:
    """The stage to offer for an application at ``stage``; None when nothing should change.

    Only moves the tracker allows, and never a step back: an interview email that arrives
    after the offer is old news."""
    to = LEADS_TO.get(kind)
    if to is None or to not in MOVES[stage]:
        return None
    if stage in STEPS and to in STEPS and STEPS.index(to) < STEPS.index(stage):
        return None
    return to
