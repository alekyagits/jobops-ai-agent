// The template for role-tailored resumes (JOB-71): one column, real text, standard headings
// (Summary, Skills, Experience, Projects, Education, Certifications, Achievements), so that
// applicant tracking systems read it in the order a person does. See docs/adr/0006.
//
// All text comes from JSON and is placed as strings: nothing in it can act as markup.
#let r = json(bytes(sys.inputs.resume))

#set document(title: r.name + " - Resume", author: r.name)
#set page(paper: "a4", margin: (x: 1.8cm, y: 1.5cm))
// No hyphens or joined letters such as "ffi": they can break a search for a word.
#set text(font: "Libertinus Serif", size: 10.5pt, lang: "en", hyphenate: false, ligatures: false)
#set par(leading: 0.55em, spacing: 0.7em)
#set list(marker: [•], indent: 0.2em, body-indent: 0.5em, spacing: 0.55em)

#show heading.where(level: 1): it => align(center, text(size: 20pt, it.body))
#show heading.where(level: 2): it => block(above: 1.0em, below: 0.55em, sticky: true, width: 100%, {
  text(size: 12pt, it.body)
  v(-0.75em)
  line(length: 100%, stroke: 0.5pt)
})
#show heading.where(level: 3): it => text(size: 10.5pt, it.body)

// "Title, place" on the left and the dates on the right, in that reading order.
#let entry(title, place, dates) = block(above: 0.85em, below: 0.5em, sticky: true, width: 100%, {
  box(heading(level: 3, title))
  if place != "" [, #place]
  if dates != "" { h(1fr); [ ]; box(dates) }
})

= #r.name
#if r.contact.len() > 0 {
  align(center, r.contact.map(c => if c.url == "" { c.text } else { link(c.url, c.text) }).join(" | "))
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

#for section in r.sections [
  == #section.title
  #for item in section.entries {
    entry(item.title, item.place, item.dates)
    if item.note != "" { block(above: 0.3em, below: 0.4em, text(size: 9.5pt, item.note)) }
    for line in item.lines { list.item(line) }
  }
]

#if r.achievements.len() > 0 [
  == Achievements
  #for line in r.achievements { list.item(line) }
]
