"""The text of an uploaded resume, a Word (.docx) or PDF file (JOB-103).

A file from outside can be made to harm the program that opens it. So ``read_resume`` checks
its kind by its content and opens it in a process of its own, which has none of JobOps'
settings, little memory and little time. Only text comes back, and nothing is written to disk.

    python -m jobops.resume_text < resume.pdf      # what that process does
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import zipfile
from io import BytesIO

LARGEST_FILE = 5 * 1024 * 1024
LARGEST_TEXT = 60_000
SHORTEST_TEXT = 200
PAGES = 10
#: What a .docx may grow to when unpacked: all of it, and its XML, which is held in memory
UNPACKED, UNPACKED_XML = 50 * 1024 * 1024, 10 * 1024 * 1024
PARTS = 1000
TIME_S = 20
MEMORY = 1024 * 1024 * 1024

UNREADABLE = "This file cannot be read. Save it again as .docx or PDF, then upload the new file."
#: What the reading process needs from the environment: nothing of JobOps
_ENVIRONMENT = ("PATH", "SYSTEMROOT", "LD_LIBRARY_PATH")
#: Reading takes memory, so only two files at a time
_slots = threading.BoundedSemaphore(2)
_LIGATURES = {"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "\u00a0": " ", "\u00ad": ""}


class ResumeError(ValueError):
    """The file will not do; the text tells the person why."""


def kind_of(data: bytes) -> str:
    """``pdf`` or ``docx``, going by the content: a file's name can say anything."""
    if not data:
        raise ResumeError("Choose a file first.")
    if len(data) > LARGEST_FILE:
        raise ResumeError("This file is larger than 5 MB.")
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"PK\x03\x04"):
        return "docx"
    if data.startswith(b"\xd0\xcf\x11\xe0"):
        raise ResumeError(
            "This is an old Word file, or one with a password. Save it as .docx without a "
            "password, then upload that."
        )
    raise ResumeError("Upload a Word file (.docx) or a PDF.")


def read_resume(data: bytes) -> str:
    """The text of the file. Raises ``ResumeError``."""
    kind_of(data)
    environment = {k: v for k, v in os.environ.items() if k.upper() in _ENVIRONMENT}
    try:
        with _slots:
            done = subprocess.run(
                [sys.executable, "-m", "jobops.resume_text"],
                input=data,
                capture_output=True,
                timeout=TIME_S,
                env=environment | {"PYTHONIOENCODING": "utf-8"},
                check=True,
            )
        answer = json.loads(done.stdout)
    except (subprocess.SubprocessError, ValueError) as exc:
        raise ResumeError(UNREADABLE) from exc
    if "problem" in answer:
        raise ResumeError(answer["problem"])
    return answer["text"]


# --- inside the process -----------------------------------------------------------------


def extract(data: bytes) -> str:
    text = _clean(_pdf(data) if kind_of(data) == "pdf" else _docx(data))
    if len(text) < SHORTEST_TEXT:
        raise ResumeError(
            "There is hardly any text in this file. A scanned resume is only a picture: "
            "upload the Word file, or a PDF saved from Word."
        )
    if len(text) > LARGEST_TEXT:
        raise ResumeError("This is too long for a resume.")
    return text


def _pdf(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(data))
    if reader.is_encrypted:
        raise ResumeError("This PDF has a password. Save it without one, then upload that.")
    if len(reader.pages) > PAGES:
        raise ResumeError(f"This PDF has more than {PAGES} pages.")
    return "\n".join(page.extract_text() for page in reader.pages)


def _docx(data: bytes) -> str:
    from jobops.role_tailoring.inputs import docx_text

    with zipfile.ZipFile(BytesIO(data)) as package:
        parts = package.infolist()
        if "word/document.xml" not in package.namelist():
            raise ResumeError("Upload a Word file (.docx) or a PDF.")
        xml = sum(p.file_size for p in parts if p.filename.lower().endswith((".xml", ".rels")))
        if len(parts) > PARTS or xml > UNPACKED_XML or sum(p.file_size for p in parts) > UNPACKED:
            raise ResumeError("This Word file is too large when it is opened.")
    return docx_text(data)


def _clean(text: str) -> str:
    """Without control characters, which a database refuses, and with ordinary letters."""
    for odd, plain in _LIGATURES.items():
        text = text.replace(odd, plain)
    text = text.encode("utf-8", "ignore").decode()
    text = re.sub(r"[^\S\n]+", " ", text.replace("\r", "\n"))
    text = "".join(c for c in text if c == "\n" or c.isprintable())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(x.strip() for x in text.split("\n"))).strip()


def _limit_memory() -> None:
    if sys.platform != "win32":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
        resource.setrlimit(resource.RLIMIT_CPU, (TIME_S, TIME_S))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))  # it may not write a file


def main() -> None:
    _limit_memory()
    try:
        answer = {"text": extract(sys.stdin.buffer.read(LARGEST_FILE + 1))}
    except ResumeError as exc:
        answer = {"problem": str(exc)}
    except Exception:  # whatever a broken file makes a library do
        answer = {"problem": UNREADABLE}
    sys.stdout.write(json.dumps(answer))


if __name__ == "__main__":
    main()
