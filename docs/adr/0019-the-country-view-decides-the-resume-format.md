# 0019: The country view decides the resume format

- **Status:** Accepted
- **Date:** 2026-12-27
- **Jira:** JOB-141

## Context

A resume took its format from the job's location (JOB-112), and only the paper, the phone number
and the spelling changed. The role instructions are written for India, so a resume for a US job
still read and looked like an Indian one. For a job open in both countries, the India or USA button
the person had clicked made no difference.

## Decision

- **Tailor resume** saves the country the person is looking at with the request. Without one, the
  job's country counts, and then the profile's.
- The finished resume keeps its country, so its format does not change later.
- The agent gets rules for that country after the role's instructions. For the United States they
  take priority over what the instructions say about India. The role files stay as they are.
- US resumes have their own layout: a sans-serif font, the person's latest job title under the
  name, Experience and Projects before Skills, and certifications and education on single lines.
- The font is Open Sans, kept in the package under the Apache License 2.0, because the image has no
  system fonts and a resume must look the same everywhere.

## Consequences

- The title under the name is one the person has held, never the title of the posting.
- A new country needs a style, rules for the agent and, if it wants one, a layout.
- Resumes made before this have no country of their own and follow the job, as before.
- A resume made straight from the experience bank keeps one layout for every country.

## Alternatives considered

- **Role instructions per country:** twelve private files to keep alike instead of six.
- **One layout for both:** simpler, but recruiters in the two countries expect a different order.
