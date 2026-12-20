"""A small notes app for the labs. Standard library only; notes live in memory."""

from __future__ import annotations

import json
import os
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Notes</title></head>
<body>
<h1>Notes</h1>
<form id="add">
  <label for="text">New note</label>
  <input id="text" name="text">
  <button type="submit">Add</button>
</form>
<p id="error" role="alert"></p>
<ul id="notes"></ul>
<script>
const list = document.querySelector("#notes");
const error = document.querySelector("#error");
const input = document.querySelector("#text");

async function show() {
  const notes = await (await fetch("/api/notes")).json();
  list.replaceChildren(...notes.map((note) => {
    const item = document.createElement("li");
    const text = document.createElement("span");
    text.textContent = note.text;
    const remove = document.createElement("button");
    remove.textContent = "Delete";
    remove.onclick = async () => {
      await fetch(`/api/notes/${note.id}`, { method: "DELETE" });
      await show();
    };
    item.append(text, " ", remove);
    return item;
  }));
}

document.querySelector("#add").onsubmit = async (event) => {
  event.preventDefault();
  const response = await fetch("/api/notes", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text: input.value }),
  });
  error.textContent = response.ok ? "" : (await response.json()).error;
  if (response.ok) input.value = "";
  await show();
};
show();
</script>
</body>
</html>
"""


class NotesServer(ThreadingHTTPServer):
    """The web server together with the notes it keeps."""

    def __init__(self, address: tuple[str, int]) -> None:
        super().__init__(address, Handler)
        self.lock = threading.Lock()
        self.notes: dict[int, str] = {}
        self.next_id = 1


class Handler(BaseHTTPRequestHandler):
    server: NotesServer

    def do_GET(self) -> None:
        if self.path == "/":
            self._send(HTTPStatus.OK, PAGE.encode(), "text/html; charset=utf-8")
        elif self.path == "/healthz":
            self._json(HTTPStatus.OK, {"status": "ok"})
        elif self.path == "/api/notes":
            with self.server.lock:
                notes = [{"id": key, "text": text} for key, text in self.server.notes.items()]
            self._json(HTTPStatus.OK, notes)
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path != "/api/notes":
            self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        text = data.get("text") if isinstance(data, dict) else None
        if not isinstance(text, str) or not text.strip():
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Text is required"})
            return
        with self.server.lock:
            note_id = self.server.next_id
            self.server.next_id += 1
            self.server.notes[note_id] = text.strip()
        self._json(HTTPStatus.CREATED, {"id": note_id, "text": text.strip()})

    def do_DELETE(self) -> None:
        prefix, _, note_id = self.path.rpartition("/")
        found = None
        if prefix == "/api/notes" and note_id.isdecimal():
            with self.server.lock:
                found = self.server.notes.pop(int(note_id), None)
        if found is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
        else:
            self._send(HTTPStatus.NO_CONTENT, b"", None)

    def _json(self, status: HTTPStatus, data: object) -> None:
        self._send(status, json.dumps(data).encode(), "application/json")

    def _send(self, status: HTTPStatus, body: bytes, content_type: str | None) -> None:
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    address = (os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8000")))
    print(f"Notes app on http://{address[0]}:{address[1]}", flush=True)
    NotesServer(address).serve_forever()


if __name__ == "__main__":
    main()
