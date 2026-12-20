"""Page object: the only place that knows how the notes page is built."""

from __future__ import annotations

from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.support import expected_conditions as ec
from selenium.webdriver.support.wait import WebDriverWait


class NotesPage:
    ADD = (By.CSS_SELECTOR, "#add button")
    ERROR = (By.ID, "error")
    INPUT = (By.ID, "text")

    def __init__(self, driver: WebDriver, url: str) -> None:
        self.driver = driver
        self.url = url
        self.wait = WebDriverWait(driver, 10)

    def open(self) -> None:
        self.driver.get(self.url)
        self.wait.until(ec.element_to_be_clickable(self.ADD))

    def add(self, text: str) -> None:
        self.driver.find_element(*self.INPUT).send_keys(text)
        self.driver.find_element(*self.ADD).click()

    def delete(self, text: str) -> None:
        self.wait.until(
            ec.element_to_be_clickable((By.XPATH, f"//li[span='{text}']/button"))
        ).click()

    def wait_for_note(self, text: str) -> None:
        self.wait.until(ec.visibility_of_element_located(self._note(text)))

    def wait_until_gone(self, text: str) -> None:
        self.wait.until(ec.invisibility_of_element_located(self._note(text)))

    def wait_for_error(self) -> str:
        self.wait.until(lambda driver: driver.find_element(*self.ERROR).text != "")
        return self.driver.find_element(*self.ERROR).text

    @staticmethod
    def _note(text: str) -> tuple[str, str]:
        return (By.XPATH, f"//li/span[.='{text}']")
