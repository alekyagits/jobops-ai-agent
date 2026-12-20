"""Tests for the notes app, over real HTTP on a free port."""

from __future__ import annotations

import json
import threading
import unittest
from http.client import HTTPConnection

from app import NotesServer


class NotesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.server = NotesServer(("127.0.0.1", 0))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method: str, path: str, body: str | None = None) -> tuple[int, str]:
        connection = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        self.addCleanup(connection.close)
        connection.request(method, path, body)
        response = connection.getresponse()
        return response.status, response.read().decode()

    def test_health(self) -> None:
        self.assertEqual(self.call("GET", "/healthz"), (200, '{"status": "ok"}'))

    def test_page_has_the_title(self) -> None:
        status, page = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("<h1>Notes</h1>", page)

    def test_add_list_and_delete(self) -> None:
        status, body = self.call("POST", "/api/notes", '{"text": " Learn Jenkins "}')
        self.assertEqual(status, 201)
        note = json.loads(body)
        self.assertEqual(note["text"], "Learn Jenkins")
        self.assertEqual(json.loads(self.call("GET", "/api/notes")[1]), [note])
        self.assertEqual(self.call("DELETE", f"/api/notes/{note['id']}")[0], 204)
        self.assertEqual(self.call("GET", "/api/notes"), (200, "[]"))

    def test_rejects_bad_notes(self) -> None:
        for body in ('{"text": "  "}', "{}", "[]", "not json"):
            with self.subTest(body=body):
                self.assertEqual(self.call("POST", "/api/notes", body)[0], 400)

    def test_unknown_note(self) -> None:
        self.assertEqual(self.call("DELETE", "/api/notes/99")[0], 404)


if __name__ == "__main__":
    unittest.main()
