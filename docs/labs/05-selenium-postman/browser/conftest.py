"""Fixtures: a browser in the chrome container, and the opened notes page."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from notes_page import NotesPage
from selenium import webdriver
from selenium.webdriver.remote.webdriver import WebDriver

GRID_URL = os.environ.get("GRID_URL", "http://localhost:4444")
# The browser runs in a container, so it uses the app's name on the Docker network.
APP_URL = os.environ.get("APP_URL", "http://notes:8000")


@pytest.fixture
def driver() -> Iterator[WebDriver]:
    driver = webdriver.Remote(GRID_URL, options=webdriver.ChromeOptions())
    yield driver
    driver.quit()


@pytest.fixture
def page(driver: WebDriver) -> NotesPage:
    page = NotesPage(driver, APP_URL)
    page.open()
    return page
