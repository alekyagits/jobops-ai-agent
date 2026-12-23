"""Fail if a Docker image holds private files (JOB-93).

    python scripts/ci/check_image_files.py jobops:dev

The image is public, and a file deleted in a later layer can still be read from the earlier
one, so this looks at every layer and not only at what a container sees. Only the standard
library is used: CI runs it before anything is installed.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path

#: Our own package inside the image. Every file must be one that git tracks.
PACKAGE = re.compile(r"^app/\.venv/lib/python[\d.]+/site-packages/jobops/(?P<file>.+)$")
#: Private wherever they are.
PRIVATE = (
    re.compile(r"(^|/)\.env(\.[^/]*)?$"),
    re.compile(r"\.(dump|dump\.part|sql\.gz|docx|pdf)$"),
    re.compile(r"(^|/)profiles/.*\.ya?ml$"),
    re.compile(r"(^|/)(prompts|resumes|backups)/[^/]+\.(md|txt|json)$"),
    re.compile(r"(^|/)\.git/"),
    re.compile(r"(^|/)id_(rsa|ecdsa|ed25519)$"),
)
#: The blank document that comes with python-docx.
KNOWN = re.compile(r"/site-packages/docx/templates/default\.docx$")


def problems(files: Iterable[str], tracked: set[str]) -> list[str]:
    """Files that must not be in the image. ``tracked``: git's files under src/jobops."""
    found: set[str] = set()
    for name in files:
        path = name.removeprefix("./").lstrip("/")
        if "/.wh." in path:  # a layer's note that a file was deleted, not a file
            continue
        ours = PACKAGE.match(path)
        if ours:
            if "__pycache__/" not in path and ours["file"] not in tracked:
                found.add(f"{path}: not in git")
        elif path.startswith("app/") and not path.startswith("app/.venv/"):
            found.add(f"{path}: only the installed app belongs in /app")
        if any(p.search(path) for p in PRIVATE) and not KNOWN.search(path):
            found.add(f"{path}: looks private")
    return sorted(found)


def files_in(saved: Path) -> Iterator[str]:
    """Every file in every layer of a ``docker save`` archive."""
    with tarfile.open(saved) as image:
        manifest = image.extractfile("manifest.json")
        assert manifest is not None  # noqa: S101 - docker save always writes it
        for entry in json.load(manifest):
            for layer in entry["Layers"]:
                with tarfile.open(fileobj=image.extractfile(layer)) as files:
                    yield from (f.name for f in files if not f.isdir())


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: check_image_files.py IMAGE", file=sys.stderr)
        return 2
    git = ["git", "ls-files", "-z", "src/jobops"]
    listed = subprocess.run(git, capture_output=True, text=True, check=True).stdout  # noqa: S603
    tracked = {f.removeprefix("src/jobops/") for f in listed.split("\0") if f}
    with tempfile.TemporaryDirectory() as folder:
        saved = Path(folder) / "image.tar"
        subprocess.run(["docker", "save", "--output", str(saved), argv[0]], check=True)  # noqa: S603, S607
        files = list(files_in(saved))
    if not any(PACKAGE.match(f.lstrip("./")) for f in files):
        print("!! the app is not in the image: is this the right one?", file=sys.stderr)
        return 1
    bad = problems(files, tracked)
    for line in bad:
        print(f"!! {line}", file=sys.stderr)
    print(f"{len(files)} files in {argv[0]}, {len(bad)} that must not be there")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
