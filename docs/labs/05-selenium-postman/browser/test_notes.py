"""What a person does on the notes page. Each test uses its own note text."""

from __future__ import annotations

import uuid

import pytest
from notes_page import NotesPage


@pytest.fixture
def text() -> str:
    return f"note {uuid.uuid4()}"


def test_title(page: NotesPage) -> None:
    assert page.driver.title == "Notes"


def test_a_note_is_still_there_after_a_reload(page: NotesPage, text: str) -> None:
    page.add(text)
    page.wait_for_note(text)
    page.open()
    page.wait_for_note(text)


def test_delete_a_note(page: NotesPage, text: str) -> None:
    page.add(text)
    page.wait_for_note(text)
    page.delete(text)
    page.wait_until_gone(text)


def test_an_empty_note_shows_an_error(page: NotesPage) -> None:
    page.add("")
    assert page.wait_for_error() == "Text is required"
