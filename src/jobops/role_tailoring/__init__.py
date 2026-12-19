"""Resumes tailored with a role's prompt pack, from a base resume (JOB-71).

A model gets one role's instructions (a local file, see ``prompts``) word for word, and a
message with the person's base resume, the job and their experience bank. Its answer is one
JSON object that must fit ``resume_output.schema.json``. JobOps then puts back the facts a
model may not change (name, contact details, employers, dates, education), checks that every
number and skill comes from the base resume or the bank, and makes a PDF of at most two pages.

The work reaches the model like all LLM work: through ``jobops.llm`` (ADR 0005).
"""
