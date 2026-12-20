# Sample app

A small notes app for labs 3 and 5. It uses only the Python standard library and keeps
notes in memory, so a restart empties it.

| Request | Result |
| --- | --- |
| `GET /` | The web page |
| `GET /healthz` | `{"status": "ok"}` |
| `GET /api/notes` | All notes |
| `POST /api/notes` with `{"text": "..."}` | 201 and the new note, or 400 if the text is empty |
| `DELETE /api/notes/<id>` | 204, or 404 if there is no such note |

Run it with `python3 app.py` and its tests with `python3 -m unittest`. `HOST` (default
`127.0.0.1`) and `PORT` (default `8000`) change the address.
