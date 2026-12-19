# 0008: Keep the starting score weights

- **Status:** Accepted
- **Date:** 2026-12-19
- **Jira:** JOB-40

## Context

The pre-score adds up five dimensions: role fit 30, skills 30, experience 20, location 15 and
freshness 5. Those weights were a first guess. JOB-40 checks them against an eval set of
postings the job seeker rated good (would apply), maybe or bad.

The set has 48 postings, drawn mostly from all parts of the ranking: 22 good, 6 maybe and 20
bad. The first pass had no bad ratings, so no set of weights could be told from another. The
20 were then changed to bad in a review with the job seeker, for two reasons: the job is not
engineering, or it asks for 8 years or more.

We compared 1,443 sets of weights on two measures:

- **precision@10**, the share of the 10 best-ranked postings rated good;
- **pair order**, the share of pairs with different ratings that are ranked the right way
  round (0.5 is chance). It uses all 48 postings, so it can separate sets that tie on the
  first measure.

| Weights (role, skills, experience, location, freshness) | precision@10 | Pair order |
| --- | --- | --- |
| **30 / 30 / 20 / 15 / 5 (current)** | **1.00** | **0.880** |
| 35 / 25 / 30 / 10 / 0 (best of all) | 1.00 | 0.895 |

516 of the sets reach a precision@10 of 1.00. To see whether the small gain is real, we chose
the best weights on a random half of the ratings and measured them on the other half, 60
times. The chosen weights beat the current ones 5 times out of 60, and were 0.046 worse on
pair order in the median split.

## Decision

Keep **30 / 30 / 20 / 15 / 5**, with a precision@10 of **1.00** on 48 ratings.

## Consequences

- Scores do not change, so nothing has to be scored again.
- This shows that the ratings give no reason to change the weights, not that the weights are
  the best possible. 1.00 is also the highest precision@10 there is, so this set cannot show
  an improvement on that measure.
- The bad ratings follow two rules that role fit and experience already measure, which favours
  those two dimensions.
- Save, Skip and Applied add ratings as the job list is used. Look again at about 150 ratings
  with bad ones given posting by posting, or when precision@10 falls below 0.7.

## Alternatives considered

- **The best-scoring set (35 / 25 / 30 / 10 / 0):** its gain did not hold on ratings it was
  not chosen on, and it would ignore how old a posting is.
- **Wait for more ratings:** the current weights stay in use either way, and the eval runs
  after every ingest run, so a drop will show.
