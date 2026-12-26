// The template for role-tailored resumes (JOB-71): one column, real text, standard headings
// (Summary, Skills, Experience, Projects, Education, Achievements, Certifications), so that
// applicant tracking systems read it in the order a person does. See docs/adr/0006.
//
// All text comes from JSON and is placed as strings: nothing in it can act as markup.
#let r = json(bytes(sys.inputs.resume))

// Text size and line spacing, each from 0 (tightest) to 1 (roomiest); render.py picks them
// so the pages are full.
#let sized(tight, roomy) = tight + (roomy - tight) * float(sys.inputs.size)
#let spaced(tight, roomy) = tight + (roomy - tight) * float(sys.inputs.air)
#let margin-y = sized(1.4cm, 1.9cm)

#set document(title: r.name + " - Resume", author: r.name)
#set page(paper: r.paper, margin: (x: sized(1.7cm, 2.1cm), y: margin-y))
// No hyphens or joined letters such as "ffi": they can break a search for a word.
#set text(font: "Libertinus Serif", size: sized(10pt, 11.5pt), lang: "en", hyphenate: false, ligatures: false)
#set par(leading: spaced(0.52em, 0.85em), spacing: spaced(0.65em, 1em))
#set list(marker: [•], indent: 0.2em, body-indent: 0.5em, spacing: spaced(0.52em, 0.9em))

#show heading.where(level: 1): it => align(center, text(size: 20pt, it.body))
#show heading.where(level: 2): it => block(above: spaced(0.95em, 1.6em), below: spaced(0.55em, 0.75em), sticky: true, width: 100%, {
  text(size: sized(11.5pt, 13pt), it.body)
  v(-0.75em)
  line(length: 100%, stroke: 0.5pt)
})
#show heading.where(level: 3): it => text(size: sized(10pt, 11.5pt), it.body)

// "Title, place" on the left and the dates on the right, in that reading order. A long title
// wraps in its own column, so the dates stay at the right.
#let entry(title, place, dates) = block(above: spaced(0.8em, 1.3em), below: spaced(0.5em, 0.75em), sticky: true, width: 100%, {
  grid(columns: (1fr, auto), column-gutter: 1em, {
    box(heading(level: 3, title))
    if place != "" [, #place]
  }, dates)
})

= #r.name
#if r.contact.len() > 0 {
  align(center, r.contact.map(c => box(if c.url == "" { c.text } else { link(c.url, c.text) })).join(" | "))
}

#if r.summary != "" [
  == Summary
  #r.summary
]

#if r.skills.len() > 0 [
  == Skills
  #for group in r.skills [
    #if group.category != "" [*#group.category:* ]#group.items.join(", ")
    #linebreak()
  ]
]

#let entries(items) = {
  for item in items {
    entry(item.title, item.place, item.dates)
    if item.note != "" { block(above: 0.3em, below: 0.55em, sticky: true, text(size: sized(9.5pt, 10.5pt), item.note)) }
    for line in item.lines { list.item(line) }
  }
}

#for section in r.sections [
  == #section.title
  #entries(section.entries)
]

#if r.achievements.len() > 0 [
  == Achievements
  #for line in r.achievements { list.item(line) }
]

#if r.certifications.len() > 0 [
  == Certifications
  #entries(r.certifications)
]

// Where the text ends, for render.py: the page, and how much of its height is used.
#context {
  let end = here().position()
  let used = (end.y - margin-y) / (page.height - 2 * margin-y)
  [#metadata((page: end.page, used: used)) <end>]
}
