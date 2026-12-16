# 0006: Resume PDFs with Typst

- **Status:** Accepted
- **Date:** 2026-12-16
- **Jira:** JOB-52

## Context

Tailored resumes (R9) need a PDF that applicant tracking systems read correctly: real text, in
the order a person reads it. It has to be made on the Windows laptop and in the slim app
container, from the same source. The candidates were Typst, and HTML turned into a PDF.

Both were tried with the same one-page resume, on Windows and in `python:3.12-slim-bookworm`,
reading the text back with pypdf:

| | Typst 0.15.2 | WeasyPrint 70.0 (HTML) |
| --- | --- | --- |
| Windows | works after `uv add` | does not import; needs the GTK libraries installed |
| Slim container | works after `pip install` | needs Pango from apt |
| Text read back | in reading order | bullet marks gathered at the end of the page |
| Tagged PDF | by default | not by default |
| Installed size in the container | 84 MB | about 76 MB of Python packages, 13 MB from apt |

## Decision

- Use Typst through the `typst` Python package, with one template, `jobops/data/resume.typ`.
- The template has one column, plain section names, no hyphenation and no ligatures.
- Text reaches the template as JSON strings, never as Typst source, so a `#` or `*` in a
  bullet is printed and nothing in a job posting or a model's answer can run.
- Use only the fonts that come with the package, so the PDF is the same on every computer.
- Tests read the PDF back with pypdf and check the order and every line.

## Consequences

- One dependency with no system libraries; the image grows by 84 MB.
- The template is in Typst's own language, not HTML and CSS.
- The bundled fonts cover Latin text. A name in an Indian script would need a font added.
- Reading back with one library does not prove that every tracking system reads it the same.

## Alternatives considered

- **WeasyPrint:** templates in familiar HTML and Jinja2, but see the table.
- **Chromium printing HTML:** not tried. It needs a whole browser in the image.
