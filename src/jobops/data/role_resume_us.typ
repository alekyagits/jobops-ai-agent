// The template for role-tailored resumes in the United States (JOB-141): one column, real text
// and standard headings like role_resume.typ, in the order American recruiters expect (Summary,
// Experience, Projects, Skills, Achievements, Certifications, Education). See docs/adr/0019.
//
// All text comes from JSON and is placed as strings: nothing in it can act as markup.
#let r = json(bytes(sys.inputs.resume))

// Text size and line spacing, each from 0 (tightest) to 1 (roomiest); render.py picks them
// so the pages are full.
#let sized(tight, roomy) = tight + (roomy - tight) * float(sys.inputs.size)
#let spaced(tight, roomy) = tight + (roomy - tight) * float(sys.inputs.air)
#let margin-y = sized(1.4cm, 1.9cm)

#set document(title: r.name + " - Resume", author: r.name)
#set page(paper: r.paper, margin: (x: sized(1.6cm, 2cm), y: margin-y))
// No hyphens or joined letters such as "ffi": they can break a search for a word.
#set text(font: "Open Sans", size: sized(9pt, 11.5pt), lang: "en", hyphenate: false, ligatures: false)
#set par(leading: spaced(0.5em, 0.85em), spacing: spaced(0.6em, 1em))
#set list(marker: [•], indent: 0.4em, body-indent: 0.6em, spacing: spaced(0.5em, 0.9em))

#show heading.where(level: 1): it => align(center, text(size: 18pt, it.body))
#show heading.where(level: 2): it => block(above: spaced(1em, 1.6em), below: spaced(0.6em, 0.8em), sticky: true, text(size: sized(10.5pt, 13pt), it.body))
#show heading.where(level: 3): it => text(size: sized(9pt, 11.5pt), it.body)

// The dates have their own column, so a long title wraps beside them.
#let row(left, right, sticky: false) = block(above: spaced(0.7em, 1.2em), below: spaced(0.5em, 0.75em), sticky: sticky, width: 100%, grid(columns: (1fr, auto), column-gutter: 1em, left, right))

= #r.name
#align(center, {
  if r.headline != "" { [#r.headline]; linebreak() }
  r.contact.map(c => box(if c.url == "" { c.text } else { link(c.url, c.text) })).join(" | ")
})
#line(length: 100%, stroke: 0.5pt)

#if r.summary != "" [
  == Summary
  #r.summary
]

#for section in r.sections.filter(s => s.title != "Education") [
  == #section.title
  #for item in section.entries {
    row({
      box(heading(level: 3, item.title))
      if item.place != "" [ | #item.place]
    }, item.dates, sticky: true)
    if item.note != "" { block(above: 0.3em, below: 0.55em, sticky: true, item.note) }
    for line in item.lines { list.item(line) }
  }
]

#if r.skills.len() > 0 [
  == Skills
  #for group in r.skills [
    #if group.category != "" [*#group.category:* ]#group.items.join(", ")
    #linebreak()
  ]
]

#if r.achievements.len() > 0 [
  == Achievements
  #for line in r.achievements { list.item(line) }
]

#if r.certifications.len() > 0 [
  == Certifications
  #r.certifications.map(c => (c.title, c.place, c.note, c.dates).filter(x => x != "").join(", ")).join(" | ")
]

#for section in r.sections.filter(s => s.title == "Education") [
  == Education
  #for item in section.entries {
    row({
      box(heading(level: 3, item.title))
      for more in (item.place, ..item.lines).filter(x => x != "") [ | #more]
    }, item.dates)
  }
]

// Where the text ends, for render.py: the page, and how much of its height is used.
#context {
  let end = here().position()
  let used = (end.y - margin-y) / (page.height - 2 * margin-y)
  [#metadata((page: end.page, used: used)) <end>]
}
