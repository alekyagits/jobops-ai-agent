# JobOps Resume Tailoring Prompts

This folder holds the instructions the JobOps agent sends to a language model to tailor a candidate's resume to a job description (JD). One file per role.

## Files

| File | Purpose |
|---|---|
| `sre.md` | Tailoring instructions for SRE applications |
| `devops.md` | Tailoring instructions for DevOps applications |
| `developer.md` | Tailoring instructions for Developer applications |
| `software-engineer.md` | Tailoring instructions for Software Engineer applications |
| `dba.md` | Tailoring instructions for DBA applications |
| `automation-engineer.md` | Tailoring instructions for Automation Engineer applications |
| `resume_output.schema.json` | JSON Schema for the model's output. Validate every response against it. |
| `README.md` | This file: how the system works |

Every role file is self-contained, with the same structure:

1. Inputs
2. Truth rules
3. Process
4. Bullet formula
5. Human tone
6. Layout and India rules
7. **Role playbook** (the only section that differs between files)
8. Output format (strict JSON)
9. Final self-check

## End-to-end flow

```
Candidate applies for a job in the JobOps portal (role + JD)
        │
        ▼
1. Pick the prompt file for the role        e.g. role "devops" → prompts/devops.md
2. Load the candidate's base resume         .docx for (candidate, role) → extract plain text
3. Load the candidate's data bank           verified skills, metrics, projects, certs
4. Call the language model
      system  = contents of the role .md file
      user    = the three inputs, each wrapped in its own tag (see "Request contract")
5. Parse the response as JSON
6. Validate it against resume_output.schema.json
      invalid → retry once, sending the validation error back to the model
      still invalid → fail the job and log the raw response
7. status == "error" → show the warnings to the candidate, stop
8. Render resume{} to PDF (2 pages, single column, ATS-safe)
9. Show the candidate: the PDF, match_report, knockout_warnings, questions_for_candidate, change_log
10. Candidate answers questions → answers go into the data bank → re-run from step 3
```

## Role mapping

| Portal role | Prompt file | `role` value in the output |
|---|---|---|
| SRE | `sre.md` | `sre` |
| DevOps | `devops.md` | `devops` |
| Developer | `developer.md` | `developer` |
| Software Engineer | `software-engineer.md` | `software_engineer` |
| DBA | `dba.md` | `dba` |
| Automation Engineer | `automation-engineer.md` | `automation_engineer` |

## Request contract

The **system prompt** is the role file's contents, word for word. Don't edit or template it at runtime.

The **user message** contains the three inputs, in this shape:

```
<base_resume>
{plain text extracted from the candidate's .docx for this role}
</base_resume>

<job_description>
{full JD text}
</job_description>

<data_bank>
{candidate's data bank, JSON or text; if it is fetched through a tool/connection instead, say so here}
</data_bank>

Tailor the resume for this job. Return only the JSON object.
```

Rules:
- The names `base_resume`, `job_description` and `data_bank` must match exactly, because the prompt refers to them.
- If the data bank can't be loaded, still send the empty tag. The model will continue and add a warning.
- If the base resume is missing, don't call the model. Fail early.

## Response contract

- A single JSON object, valid against `resume_output.schema.json`.
- `status`: `"ok"` or `"error"`.
- `resume`: the content to render. Map it to the PDF template as follows: header, summary, skills, experience, projects, education, certifications, achievements.
- Everything else (`match_report`, `keywords_added`, `knockout_warnings`, `questions_for_candidate`, `change_log`, `warnings`) is for the candidate and the portal UI. It never goes into the PDF.

If the model wraps the JSON in markdown fences, strip them before parsing.

## Rules the code must enforce (don't trust the model alone)

1. **Locked fields:** after parsing, compare the name, email, phone, company names, employment dates and education against the base resume. If any changed, reject the output or restore the original values, and log it.
2. **Length:** if the rendered PDF goes over 2 pages, re-run the model with a note like "Output rendered to N pages; cut to 2."
3. **Schema:** always validate. Never render unvalidated output.

## Adding a new role

1. Copy any role file, for example `devops.md`.
2. Change the title line and every mention of the role name.
3. Replace section 7 (Role playbook) with the new role's guidance.
4. Change the `role` value in the section 8 schema example.
5. Add the role's value to the `role` enum in `resume_output.schema.json` and to the role mapping table above.

## Changing a shared rule

Sections 1 to 6, 8 and 9 are the same in every file. If you change one, change it in all six. Later, consider splitting them into a single `_core.md` that the code joins with the role playbook at load time.
