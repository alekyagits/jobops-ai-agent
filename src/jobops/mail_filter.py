"""Is an email about the person's own application? (JOB-149)

A company they applied to also sends newsletters, receipts and account notices, often from the
same domain, so the sender alone says nothing. Written rules only, as in ``mail_matching``:

* ``worth_reading`` looks at the sender and subject. A notice ("Updates to our Terms") or a job
  alert is out, and its text is never read.
* ``about_application`` looks at the text too. One clear sign is enough: a job system or a
  hiring team sent it, or it speaks of the person's own application.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from email.utils import parseaddr

from jobops.mail_matching import Applied, Email, about_applying, names_title, via_job_system


def _any(*patterns: str) -> re.Pattern[str]:
    return re.compile("|".join(f"(?:{p})" for p in patterns), re.I)


_THANKS = r"\bthank(?:s| you)\b.{0,20}\bfor (?:applying|your (?:job )?application)\b"
#: Subjects that can only be about an application for a job.
_SURE_SUBJECT = _any(
    _THANKS,
    r"\bjob application\b",
    r"\byour application (?:for|to|at|with|status|update)\b",
    r"\b(?:update|status|regarding|about|re)\b.{0,15}\byour application\b",
    r"\binterview (?:invit|confirm|schedul|detail|with|for)\w*\b",
    r"\binvit\w+\b.{0,40}\binterview\b",
    r"\byour (?:candidacy|(?:\w+ )?interview)\b",
)
_NOTICE = _any(
    r"\bnewsletter\b|\bdigest\b|\bwebinar\b|\bchangelog\b|\brelease notes\b",
    r"\bwhat's new\b|\bnew features?\b|\bproduct updates?\b|\bintroducing\b",
    r"\bprivacy (?:policy|notice|statement)\b|\bterms (?:of|and|&)\b|\bour (?:terms|polic)",
    r"\bsecurity (?:alert|code|notice)\b|\bpassword\b|\bverif(?:y|ication)\b|\bone[- ]time\b",
    r"\b(?:new|unusual) (?:sign|log)[- ]?in\b|\b(?:sign|log)[- ]?in (?:code|link|attempt)\b",
    r"\binvoice\b|\breceipt\b|\bbilling\b|\bsubscription\b|\bpayment\b|\byour (?:order|plan)\b",
    r"\bfree trial\b|\b\d+ ?% off\b",
    # Job alerts: jobs to apply for, not an answer
    r"\bjob ?alerts?\b|\b(?:new|recommended|more|top|similar|latest) jobs?\b",
    r"\bjobs? (?:for you|match\w*|you (?:may|might)|near|based on)\b|\b(?:is|are) hiring\b",
)
_HIRING_SENDER = _any(
    r"(?<![a-z])(?:hiring|recruit(?:ing|ment|er|ers)?|talent|careers?|jobs|hr|staffing)(?![a-z])",
    r"\bhuman resources\b|\bpeople (?:team|ops|operations)\b",
)
#: The text speaks of the person's own application.
_OWN_APPLICATION = _any(
    _THANKS,
    r"\bthank(?:s| you) for your interest in (?:joining|working|a (?:career|job)"
    r"|(?:the|our) (?:[\w/&,()-]+ ){0,8}(?:role|position|job|opening|team))\b",
    r"\byou(?:'ve| have)? (?:recently )?applied (?:for|to)\b",
    r"\b(?:received|review|reviewed|reviewing|considered|considering) your "
    r"(?:\w+ )?(?:application|resume|cv|candidacy)\b",
    r"\byour (?:\w+ )?application (?:for|to|as)\b.{0,80}\b(?:role|position|job|opening|team)\b",
    r"\byour candidacy\b|\boffer letter\b|\boffer of employment\b",
    r"\boffer you (?:the|a) (?:[\w/-]+ ){0,5}(?:role|position|job)\b",
    r"\b(?:other|another|different) (?:candidate|applicant)s?\b",
    r"\bnot (?:been )?(?:selected|shortlisted)\b",
    r"\b(?:position|role|job|vacancy) (?:has been|is|was) (?:now )?(?:filled|closed)\b",
    r"\b(?:invit|schedul|arrang|book|confirm)\w*\b.{0,50}\b(?:you|your|an|the) "
    r"(?:\w+ ){0,3}interview\b",
    r"\bi(?:'m| am) (?:a|the|your) (?:[\w-]+ ){0,3}recruiter\b",
)
#: What a company has to say stands at the top.
_READ_CHARS = 6000


def worth_reading(email: Email, at_company: Sequence[Applied]) -> bool:
    """By its headers alone. ``at_company``: the applications its sender or subject fits."""
    if _is_notice(email, at_company):
        return False
    return about_applying(email) or bool(at_company)


def about_application(email: Email, at_company: Sequence[Applied]) -> bool:
    """With its text. An email whose subject speaks of applying, but whose text could not be
    read, is left for the person."""
    if _is_notice(email, at_company):
        return False
    subject, text = _plain(email.subject), _plain(email.text[:_READ_CHARS])
    return bool(
        via_job_system(email)
        or _SURE_SUBJECT.search(subject)
        or _from_hiring_team(email.sender)
        or _OWN_APPLICATION.search(text)
        or any(names_title(f"{subject}\n{text}", job) for job in at_company)
        or (not text and about_applying(email))
    )


def _is_notice(email: Email, at_company: Sequence[Applied]) -> bool:
    """A title such as "Billing Engineer" does not make an answer a notice."""
    subject = _plain(email.subject)
    if _SURE_SUBJECT.search(subject) or any(names_title(subject, job) for job in at_company):
        return False
    return bool(_NOTICE.search(subject) or _NOTICE.search(_plain(parseaddr(email.sender)[0])))


def _from_hiring_team(sender: str) -> bool:
    name, address = parseaddr(sender)
    return bool(_HIRING_SENDER.search(f"{name} {address.rpartition('@')[0]}"))


def _plain(text: str) -> str:
    return " ".join(text.replace("\u2019", "'").split())
