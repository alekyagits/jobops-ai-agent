// The resume template (R9.3, JOB-52). One column, real text and plain headings, so that
// applicant tracking systems read it in the order a person does. See docs/adr/0006.
//
// All text comes from JSON and is placed as strings: nothing in it can act as markup.
#let r = json(bytes(sys.inputs.resume))

#set document(title: r.name + " - Resume", author: r.name)
#set page(paper: r.paper, margin: (x: 1.8cm, y: 1.6cm))
// No hyphens or joined letters such as "ffi": they can break a search for a word.
#set text(font: "Libertinus Serif", size: 10.5pt, lang: "en", hyphenate: false, ligatures: false)
#set par(leading: 0.55em, spacing: 0.7em)
#set list(marker: [•], indent: 0.2em, body-indent: 0.5em, spacing: 0.6em)

#show heading.where(level: 1): it => align(center, text(size: 20pt, it.body))
#show heading.where(level: 2): it => block(above: 1.1em, below: 0.6em, sticky: true, width: 100%, {
  text(size: 12pt, it.body)
  v(-0.75em)
  line(length: 100%, stroke: 0.5pt)
})
#show heading.where(level: 3): it => text(size: 10.5pt, it.body)

// "Title, place" on the left and the dates on the right, in that reading order. A long title
// wraps in its own column, so the dates stay at the right.
#let entry(title, place, dates) = block(above: 0.9em, below: 0.55em, sticky: true, width: 100%, {
  grid(columns: (1fr, auto), column-gutter: 1em, {
    box(heading(level: 3, title))
    if place != "" [, #place]
  }, dates)
})

= #r.name
#if r.contact.len() > 0 {
  align(center, r.contact.map(c => if c.url == "" { c.text } else { link(c.url, c.text) }).join(" | "))
}

#if r.summary.len() > 0 [
  == Summary
  #r.summary.join(" ")
]

#for section in r.sections [
  == #section.title
  #for item in section.entries {
    entry(item.title, item.place, item.dates)
    for line in item.lines { list.item(line) }
  }
]

#if r.skills.len() > 0 [
  == Skills
  #r.skills.join(", ")
]

#if r.education.len() > 0 [
  == Education
  #for item in r.education {
    entry(item.title, item.place, item.dates)
    for line in item.lines { list.item(line) }
  }
]
